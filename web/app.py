from flask import Flask, render_template, request, jsonify, send_file, Response, stream_with_context
from flask_cors import CORS
import yt_dlp
from yt_dlp.utils import DownloadCancelled
import os
import re
import requests
from pathlib import Path
import tempfile
import json
import threading
import uuid
import time
import base64
import html
import mimetypes
from urllib.parse import urlparse, parse_qs, quote, urlencode, urlunparse
from collections import defaultdict
import logging
import ipaddress
import socket
import hashlib
import math
import subprocess

# Logger yapılandırması
logging.basicConfig(level=logging.INFO, format='[%(asctime)s] %(levelname)s: %(message)s')
logger = logging.getLogger('downloader')

app = Flask(__name__)
CORS(app)
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024  # 16 MB payload sınırı

# İndirme durumları ve kuyruğu
download_queue = {}
download_status = {}
download_tasks = {}  # İndirme parametrelerini saklar
stop_events = {}     # İndirmeyi durdurmak için sinyaller
download_lock = threading.Lock()

# YouTube Data API v3 için (opsiyonel - arama için)
YOUTUBE_API_KEY = os.getenv('YOUTUBE_API_KEY', '')


def is_safe_url(url):
    """SSRF Koruması: Yalnızca http/https protokollerine izin verir ve yerel/özel IP'leri engeller"""
    if not url or not isinstance(url, str):
        return False
    try:
        parsed = urlparse(url.strip())
        if parsed.scheme.lower() not in ('http', 'https'):
            return False
        hostname = parsed.hostname
        if not hostname:
            return False
        addr_info = socket.getaddrinfo(hostname, None)
        if not addr_info:
            return False
        for family, socktype, proto, canonname, sockaddr in addr_info:
            ip_str = sockaddr[0]
            ip = ipaddress.ip_address(ip_str)
            if ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                return False
        return True
    except Exception:
        return False


def is_youtube_url(url):
    """URL'nin YouTube'a ait olup olmadığını kontrol eder"""
    if not url or not isinstance(url, str):
        return False
    parsed = urlparse(url.strip())
    netloc = parsed.netloc.lower()
    return any(domain in netloc for domain in ['youtube.com', 'youtu.be'])


def parse_youtube_url_details(url):
    """
    YouTube URL'sinden video_id ve playlist_id'yi çıkarır, her ikisinin de bulunup bulunmadığını (has_both) tespit eder.
    """
    if not url or not isinstance(url, str):
        return {'video_id': None, 'playlist_id': None, 'has_both': False}
    
    url = url.strip()
    parsed = urlparse(url)
    netloc = parsed.netloc.lower()
    
    if not any(domain in netloc for domain in ['youtube.com', 'youtu.be']):
        return {'video_id': None, 'playlist_id': None, 'has_both': False}
    
    video_id = None
    playlist_id = None
    query_params = parse_qs(parsed.query)
    
    # 1. Playlist ID tespiti (list= parametresi)
    if 'list' in query_params:
        playlist_id = query_params['list'][0].split('&')[0]
    
    # 2. Video ID tespiti
    if 'youtu.be' in netloc:
        video_id = parsed.path.lstrip('/').split('?')[0].split('&')[0]
    elif '/shorts/' in parsed.path:
        parts = parsed.path.split('/shorts/')
        if len(parts) > 1:
            video_id = parts[1].split('/')[0].split('?')[0].split('&')[0]
    elif '/embed/' in parsed.path:
        parts = parsed.path.split('/embed/')
        if len(parts) > 1:
            video_id = parts[1].split('/')[0].split('?')[0].split('&')[0]
    elif 'v' in query_params:
        video_id = query_params['v'][0].split('&')[0]
    
    # Yedek regex kontrolleri
    if not video_id:
        m = re.search(r'[?&]v=([^&#\n]+)', url)
        if m:
            video_id = m.group(1)
            
    if not playlist_id:
        m = re.search(r'[?&]list=([^&#\n]+)', url)
        if m:
            playlist_id = m.group(1)
            
    has_both = bool(video_id and playlist_id)
    return {
        'video_id': video_id,
        'playlist_id': playlist_id,
        'has_both': has_both
    }


def clean_video_url(url, mode=None):
    """
    Çoklu Platform URL Temizleyici:
    - YouTube için video_id ve playlist_id ikilemini çözer:
      - mode == 'playlist' ise: https://www.youtube.com/playlist?list={playlist_id}
      - mode == 'video' ise: https://www.youtube.com/watch?v={video_id}
      - mode belirtilmemişse:
        - Hem video hem playlist varsa her iki parametreyi de korur: https://www.youtube.com/watch?v={video_id}&list={playlist_id}
        - Yalnızca video varsa: https://www.youtube.com/watch?v={video_id}
        - Yalnızca playlist varsa: https://www.youtube.com/playlist?list={playlist_id}
    - Diğer platformları (TikTok, Twitter/X, Instagram, Gofile vb.) bozmadan korur.
    """
    if not url or not isinstance(url, str):
        return url
    
    url = url.strip()
    if is_youtube_url(url):
        details = parse_youtube_url_details(url)
        video_id = details['video_id']
        playlist_id = details['playlist_id']
        
        if mode == 'playlist' and playlist_id:
            return f"https://www.youtube.com/playlist?list={playlist_id}"
        elif mode == 'video' and video_id:
            return f"https://www.youtube.com/watch?v={video_id}"
        
        # mode belirtilmemişse
        if video_id and playlist_id:
            return f"https://www.youtube.com/watch?v={video_id}&list={playlist_id}"
        elif video_id:
            return f"https://www.youtube.com/watch?v={video_id}"
        elif playlist_id:
            return f"https://www.youtube.com/playlist?list={playlist_id}"
        return url
    
    # YouTube değilse (TikTok, Twitter/X, Instagram, diğer web siteleri), query/token'ları bozmadan koru
    return url


# Geriye dönük uyumluluk
clean_youtube_url = clean_video_url


def extract_video_id(url):
    """YouTube URL'den video ID çıkarır"""
    details = parse_youtube_url_details(url)
    if details['video_id']:
        return details['video_id']
    patterns = [
        r'(?:youtube\.com\/watch\?v=|youtu\.be\/|youtube\.com\/embed\/|youtube\.com\/shorts\/)([^&\n?#]+)',
        r'youtube\.com\/watch\?.*v=([^&\n?#]+)'
    ]
    for pattern in patterns:
        match = re.search(pattern, url)
        if match:
            return match.group(1)
    return None



def get_gofile_info(url):
    """Gofile.io dosya bilgilerini API üzerinden alır"""
GOFILE_USER_AGENT = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36'
GOFILE_LANGUAGE = 'en-US'
GOFILE_DEFAULT_SALT = '12af056dacea0b'


def get_gofile_wt(token, user_agent=None, language=None):
    """Gofile.io güncel dinamik website token (wt) hesaplayıcısı (SHA-256)"""
    ua = user_agent or GOFILE_USER_AGENT
    lang = language or GOFILE_LANGUAGE
    salt = os.getenv('GOFILE_WT_SALT', GOFILE_DEFAULT_SALT)
    time_window = math.floor(time.time() / 14400)
    raw_str = f"{ua}::{lang}::{token}::{time_window}::{salt}"
    return hashlib.sha256(raw_str.encode('utf-8')).hexdigest()


def get_gofile_wt_dynamic(token, user_agent=None, language=None):
    """
    Gofile JS salt'ı değiştiğinde Node.js sandbox aracılığıyla güncel wt.obf.js üzerinden canlı token üretir.
    Node.js yoksa veya hata olursa fallback formülüne döner.
    """
    ua = user_agent or GOFILE_USER_AGENT
    lang = language or GOFILE_LANGUAGE
    try:
        node_script = f"""
        const vm = require('vm');
        const https = require('https');

        https.get('https://gofile.io/js/wt.obf.js', (res) => {{
            let data = '';
            res.on('data', chunk => data += chunk);
            res.on('end', () => {{
                try {{
                    const sandbox = {{
                        navigator: {{ userAgent: {json.dumps(ua)}, language: {json.dumps(lang)} }},
                        location: {{ hostname: 'gofile.io', origin: 'https://gofile.io' }},
                        document: {{}},
                        Math: Math, Date: Date, parseInt: parseInt, parseFloat: parseFloat,
                        String: String, Array: Array, Object: Object, setTimeout: setTimeout, clearTimeout: clearTimeout
                    }};
                    sandbox.window = sandbox;
                    sandbox.globalThis = sandbox;
                    vm.createContext(sandbox);
                    vm.runInContext(data, sandbox);
                    const wt = sandbox.generateWT({json.dumps(token)});
                    console.log(JSON.stringify({{ wt: wt }}));
                }} catch (e) {{
                    console.log(JSON.stringify({{ error: e.message }}));
                }}
            }});
        }}).on('error', (e) => {{
            console.log(JSON.stringify({{ error: e.message }}));
        }});
        """
        proc = subprocess.run(['node', '-e', node_script], capture_output=True, text=True, timeout=12)
        if proc.returncode == 0 and proc.stdout.strip():
            res = json.loads(proc.stdout.strip())
            if 'wt' in res and res['wt']:
                logger.info("Gofile dynamic WT successfully extracted via Node.js")
                return res['wt']
    except Exception as e:
        logger.warning(f"Gofile dynamic WT generation fallback to hash: {e}")

    return get_gofile_wt(token, ua, lang)


def get_gofile_info(url):
    """Gofile.io dosya ve klasör bilgilerini güncel token ve wt güvenlik doğrulamasıyla alır"""
    try:
        match = re.search(r'gofile\.io/(?:d/|contents/)?([a-zA-Z0-9_-]+)', url)
        if not match:
            return {'error': 'Geçerli bir Gofile.io bağlantısı bulunamadı (Örn: https://gofile.io/d/XXXXXX)'}
        content_id = match.group(1)

        headers = {
            'User-Agent': GOFILE_USER_AGENT,
            'Accept-Language': 'en-US,en;q=0.9',
        }

        # 1. Token alma (Environment variable veya yeni misafir hesabı)
        token = os.getenv('GOFILE_API_TOKEN', '')
        if not token:
            acc_res = requests.post('https://api.gofile.io/accounts', headers=headers, timeout=10)
            if acc_res.status_code == 200:
                token = acc_res.json().get('data', {}).get('token', '')

        if not token:
            return {'error': 'Gofile misafir yetkilendirme jetonu (token) alınamadı.'}

        # 2. X-Website-Token (wt) oluşturma
        wt = get_gofile_wt(token, headers['User-Agent'], GOFILE_LANGUAGE)

        req_headers = {
            'Authorization': f'Bearer {token}',
            'X-Website-Token': wt,
            'X-BL': GOFILE_LANGUAGE,
            'User-Agent': headers['User-Agent'],
            'Cookie': f'accountToken={token}'
        }

        res = requests.get(f'https://api.gofile.io/contents/{content_id}', headers=req_headers, timeout=15)
        
        # 3. error-notPremium durumunda otomatik dinamik kurtarma ve retry
        res_data = res.json() if res.status_code in (200, 401) and res.text else {}
        if res.status_code == 401 or res_data.get('status') == 'error-notPremium':
            logger.info("Gofile error-notPremium received, attempting dynamic token refresh...")
            dyn_wt = get_gofile_wt_dynamic(token, headers['User-Agent'], GOFILE_LANGUAGE)
            req_headers['X-Website-Token'] = dyn_wt
            res = requests.get(f'https://api.gofile.io/contents/{content_id}', headers=req_headers, timeout=15)
            res_data = res.json() if res.status_code in (200, 401) and res.text else {}

        if res.status_code != 200:
            return {'error': f"Gofile API hatası (HTTP {res.status_code}): {res_data.get('status', 'Bilinmeyen durum')}"}

        if res_data.get('status') != 'ok':
            status_msg = res_data.get('status', 'Bilinmeyen hata')
            if status_msg == 'error-notFound':
                return {'error': 'Gofile içeriği bulunamadı veya silinmiş.'}
            elif status_msg == 'error-passwordRequired':
                return {'error': 'Bu Gofile içeriği şifrelidir.'}
            return {'error': f"Gofile hatası: {status_msg}"}

        data = res_data.get('data', {})
        if data.get('canAccess') is False:
            return {'error': 'Bu Gofile içeriğine erişim izni bulunmuyor veya parola gereklidir.'}

        children = data.get('children', {})
        files = []
        if isinstance(children, dict):
            files = list(children.values())
        elif isinstance(children, list):
            files = children
        elif data.get('type') == 'file':
            files = [data]

        if not files:
            return {'error': 'Gofile klasöründe indirilebilir dosya bulunamadı.'}

        file_item = files[0]
        file_name = file_item.get('name', f'gofile_{content_id}')
        file_size = file_item.get('size', 0)
        direct_link = file_item.get('link')
        mimetype = file_item.get('mimetype', '')

        ext = os.path.splitext(file_name)[1].lstrip('.').lower()
        if not ext and mimetype:
            guessed = mimetypes.guess_extension(mimetype)
            if guessed:
                ext = guessed.lstrip('.').lower()
        if not ext:
            ext = 'bin'

        return {
            'title': file_name,
            'file_size': file_size,
            'size': file_size,
            'is_gofile': True,
            'direct_link': direct_link,
            'extension': ext,
            'ext': ext,
            'token': token,
            'thumbnail': '',
            'duration': 0,
            'uploader': 'Gofile.io',
            'view_count': 0,
            'max_quality': 'best',
            'available_qualities': []
        }
    except Exception as e:
        logger.exception("Gofile info error")
        return {'error': f'Gofile bilgileri alınırken hata oluştu: {str(e)}'}


def get_custom_stream_info(url):
    """Özel Akış Sağlayıcısı video bilgilerini ve doğrudan akış linkini çözer"""
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
    }
    try:
        r = requests.get(url, headers=headers, timeout=15)
        if r.status_code != 200:
            return {'error': f'Özel akış sayfasına erişilemedi (HTTP {r.status_code})'}

        page_text = r.text

        # 1. Başlık ayıklama
        title = 'Özel Akış Videosu'
        og_title = re.search(r'<meta\s+property=[\'"]og:title[\'"]\s+content=[\'"](.*?)[\'"]', page_text, re.IGNORECASE)
        if not og_title:
            og_title = re.search(r'<meta\s+content=[\'"](.*?)[\'"]\s+property=[\'"]og:title[\'"]', page_text, re.IGNORECASE)
        if og_title:
            title = html.unescape(og_title.group(1)).strip()
        else:
            title_match = re.search(r'<title>(.*?)</title>', page_text, re.IGNORECASE | re.DOTALL)
            if title_match:
                title = html.unescape(title_match.group(1)).strip()

        # Başlığı temizleme
        title = re.split(r'FULL HD\s*->|More scenes of this model', title, flags=re.IGNORECASE)[0].strip()
        title = re.sub(r'\s*-\s*\[\d+:\d+\]\s*\(\d+\.\d+\.\d+\)\s*on the [^\s]+', '', title, flags=re.IGNORECASE)
        title = re.sub(r'\s*-\s*sxyprn.*$', '', title, flags=re.IGNORECASE)
        title = re.sub(r'\s+', ' ', title).strip()
        if not title:
            title = 'Özel Akış Videosu'

        # 2. Thumbnail ayıklama
        thumbnail = ''
        og_img = re.search(r'<meta\s+property=[\'"]og:image[\'"]\s+content=[\'"](.*?)[\'"]', page_text, re.IGNORECASE)
        if not og_img:
            og_img = re.search(r'<meta\s+content=[\'"](.*?)[\'"]\s+property=[\'"]og:image[\'"]', page_text, re.IGNORECASE)
        if og_img:
            img_url = og_img.group(1).strip()
            if img_url.startswith('//'):
                img_url = 'https:' + img_url
            thumbnail = img_url

        # 3. Süre ayıklama (saniye)
        duration = 0
        dur_match = re.search(r'\[(\d{1,2}):(\d{2})(?::(\d{2}))?\]', page_text)
        if dur_match:
            parts = [int(p) for p in dur_match.groups() if p is not None]
            if len(parts) == 2:
                duration = parts[0] * 60 + parts[1]
            elif len(parts) == 3:
                duration = parts[0] * 3600 + parts[1] * 60 + parts[2]

        # 4. .vidsnfo['data-vnfo'] JSON verisi
        vnfo_match = re.search(r'data-vnfo=([\'"])(.*?)\1', page_text)
        if not vnfo_match:
            return {'error': 'Özel akış video bilgisi (data-vnfo) bulunamadı.'}

        raw_vnfo = html.unescape(vnfo_match.group(2))
        try:
            vnfo_data = json.loads(raw_vnfo)
        except Exception as e:
            return {'error': f'data-vnfo JSON çözümlenemedi: {e}'}

        src = None
        if isinstance(vnfo_data, dict):
            for k, v in vnfo_data.items():
                src = v
                break
        elif isinstance(vnfo_data, str):
            src = vnfo_data

        if not src:
            return {'error': 'Video kaynak adresi bulunamadı.'}

        # Çözümleme algoritması
        tmp = src.split('/')
        s6 = sum(int(c) for c in tmp[6] if c.isdigit())
        s7 = sum(int(c) for c in tmp[7] if c.isdigit())
        raw = f"{s6}-sxyprn.com-{s7}".encode('utf-8')
        b = base64.b64encode(raw).decode('utf-8').replace('+', '-').replace('/', '_').replace('=', '.')
        tmp[1] += '8/' + b
        tmp[5] = str(int(tmp[5]) - (s6 + s7))
        full_url = 'https://sxyprn.com' + '/'.join(tmp)

        # Redirect çağrısı
        res_redirect = requests.get(
            full_url,
            headers={'User-Agent': headers['User-Agent'], 'Referer': 'https://sxyprn.com/'},
            allow_redirects=False,
            timeout=15
        )
        location = res_redirect.headers.get('Location')
        if not location:
            return {'error': 'Özel akış video yönlendirmesi (Location) alınamadı.'}

        if location.startswith('//'):
            direct_link = 'https:' + location
        elif not location.startswith('http'):
            direct_link = 'https://' + location.lstrip('/')
        else:
            direct_link = location

        return {
            'title': title,
            'duration': duration,
            'thumbnail': thumbnail,
            'direct_link': direct_link,
            'uploader': 'Özel Sağlayıcı',
            'view_count': 0,
            'max_quality': 'best',
            'available_qualities': [],
            'is_custom_stream': True,
            'extension': 'mp4',
            'ext': 'mp4'
        }
    except Exception as e:
        logger.exception("Custom stream info error")
        return {'error': f'Özel akış ayrıştırma hatası: {str(e)}'}


# Geriye dönük uyumluluk takma adı
get_sxy_info = get_custom_stream_info


def download_direct_stream(download_id, direct_link, filename, title, headers=None, expected_total=0):
    """Doğrudan HTTP/HTTPS akış linklerini chunk (64KB) olarak indirir ve progress takibi yapar."""
    temp_dir = tempfile.gettempdir()
    _, ext = os.path.splitext(filename)
    if not ext:
        ext = '.mp4'

    temp_filepath = os.path.join(temp_dir, f"{download_id}{ext}")
    part_filepath = os.path.join(temp_dir, f"{download_id}.part")

    req_headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
    }
    if headers:
        req_headers.update(headers)

    existing_bytes = 0
    if os.path.exists(part_filepath):
        existing_bytes = os.path.getsize(part_filepath)
        if existing_bytes > 0:
            req_headers['Range'] = f"bytes={existing_bytes}-"

    try:
        response = requests.get(direct_link, headers=req_headers, stream=True, timeout=20)
        if response.status_code == 206:
            file_mode = 'ab'
            content_range = response.headers.get('Content-Range', '')
            total_bytes = 0
            if '/' in content_range:
                try:
                    total_bytes = int(content_range.split('/')[-1])
                except ValueError:
                    total_bytes = 0
            if not total_bytes:
                content_len = int(response.headers.get('Content-Length', 0))
                total_bytes = existing_bytes + content_len if content_len else expected_total
        elif response.status_code in (200, 201):
            file_mode = 'wb'
            existing_bytes = 0
            content_len = int(response.headers.get('Content-Length', 0))
            total_bytes = content_len if content_len else expected_total
        else:
            response.raise_for_status()
            file_mode = 'wb'
            existing_bytes = 0
            total_bytes = expected_total

        downloaded_bytes = existing_bytes
        chunk_size = 64 * 1024  # 64 KB

        start_time = time.time()
        last_update_time = 0
        speed_window = []

        with open(part_filepath, file_mode) as f:
            for chunk in response.iter_content(chunk_size=chunk_size):
                if download_id in stop_events and stop_events[download_id].is_set():
                    percent = (downloaded_bytes / total_bytes * 100) if total_bytes > 0 else 0
                    with download_lock:
                        download_status[download_id] = {
                            'status': 'paused',
                            'percent': round(percent, 2),
                            'downloaded': downloaded_bytes,
                            'total': total_bytes,
                            'error': None
                        }
                    logger.info(f"Direct stream download {download_id} paused by user.")
                    return

                if chunk:
                    f.write(chunk)
                    downloaded_bytes += len(chunk)

                    now = time.time()
                    if now - last_update_time >= 0.25:
                        last_update_time = now
                        percent = min((downloaded_bytes / total_bytes) * 100, 99.9) if total_bytes > 0 else 0
                        speed_window.append((now, downloaded_bytes))
                        speed_window = [p for p in speed_window if now - p[0] <= 2.0]
                        if len(speed_window) > 1:
                            dt = speed_window[-1][0] - speed_window[0][0]
                            db = speed_window[-1][1] - speed_window[0][1]
                            speed = db / dt if dt > 0 else 0
                        else:
                            speed = downloaded_bytes / (now - start_time) if (now - start_time) > 0 else 0

                        eta = int((total_bytes - downloaded_bytes) / speed) if speed > 0 and total_bytes > downloaded_bytes else 0
                        with download_lock:
                            download_status[download_id] = {
                                'status': 'downloading',
                                'percent': round(percent, 2),
                                'downloaded': downloaded_bytes,
                                'total': total_bytes,
                                'speed': speed,
                                'eta': eta
                            }

        if os.path.exists(temp_filepath):
            try:
                os.remove(temp_filepath)
            except OSError:
                pass
        os.rename(part_filepath, temp_filepath)

        with download_lock:
            download_status[download_id] = {
                'status': 'completed',
                'percent': 100,
                'filename': os.path.basename(temp_filepath),
                'filepath': temp_filepath,
                'title': title
            }
        logger.info(f"Direct stream download {download_id} completed: {temp_filepath}")

    except Exception as e:
        logger.exception(f"Direct stream download error for {download_id}")
        with download_lock:
            download_status[download_id] = {
                'status': 'error',
                'error': f'İndirme sırasında bir hata oluştu: {str(e)}'
            }


def download_gofile(download_id, url, format_type='video', file_format='mp4', quality='best'):
    """Gofile.io doğrudan dosya indirmesi"""
    info = get_gofile_info(url)
    if 'error' in info:
        with download_lock:
            download_status[download_id] = {
                'status': 'error',
                'error': info['error']
            }
        return

    direct_link = info.get('direct_link')
    if not direct_link:
        with download_lock:
            download_status[download_id] = {
                'status': 'error',
                'error': 'Gofile doğrudan indirme bağlantısı bulunamadı.'
            }
        return

    title = info.get('title', 'gofile_download')
    ext = info.get('ext') or info.get('extension') or 'bin'
    filename = f"{title}.{ext}" if not title.lower().endswith(f".{ext.lower()}") else title

    req_headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
    }
    if info.get('token'):
        req_headers['Authorization'] = f"Bearer {info['token']}"
        req_headers['Cookie'] = f"accountToken={info['token']}"

    download_direct_stream(download_id, direct_link, filename, title, headers=req_headers, expected_total=info.get('file_size', 0))


def download_custom_stream(download_id, url, format_type='video', file_format='mp4', quality='best'):
    """Özel Akış Sağlayıcısı doğrudan MP4 akışı indirmesi"""
    info = get_custom_stream_info(url)
    if 'error' in info:
        with download_lock:
            download_status[download_id] = {
                'status': 'error',
                'error': info['error']
            }
        return

    direct_link = info.get('direct_link')
    if not direct_link:
        with download_lock:
            download_status[download_id] = {
                'status': 'error',
                'error': 'Özel akış doğrudan video bağlantısı alınamadı.'
            }
        return

    title = info.get('title', 'video')
    ext = 'mp4'
    filename = f"{title}.{ext}" if not title.lower().endswith('.mp4') else title

    req_headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
        'Referer': 'https://sxyprn.com/'
    }

    download_direct_stream(download_id, direct_link, filename, title, headers=req_headers)


# Geriye dönük uyumluluk takma adı
download_sxy = download_custom_stream


def get_video_info(url, lang='tr', mode=None):
    """Video bilgilerini alır, maksimum kaliteyi ve YouTube video/playlist ikilemini tespit eder"""
    if not url:
        return {'error': 'URL gerekli'}

    clean_url = clean_video_url(url, mode=mode)
    lower_url = clean_url.lower()

    if 'gofile.io' in lower_url:
        return get_gofile_info(clean_url)

    if 'sxyprn.com' in lower_url:
        return get_custom_stream_info(clean_url)

    yt_details = parse_youtube_url_details(url)

    # İstemci açıkça playlist modunu seçtiyse ve playlist ID varsa playlist bilgilerine yönlendir
    if mode == 'playlist' and yt_details.get('playlist_id'):
        return get_playlist_info(url, lang=lang, mode='playlist')

    # Video analizi için sadece video URL'si kullan (böylece yt-dlp tüm playlist'i tarayıp yavaşlamaz)
    yt_target_url = clean_video_url(url, mode='video') if is_youtube_url(url) else clean_url

    ydl_opts = {
        'quiet': True,
        'no_warnings': True,
        'headers': {
            'Accept-Language': 'tr-TR,tr;q=0.9' if lang == 'tr' else 'en-US,en;q=0.9'
        }
    }
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(yt_target_url, download=False)
            
            # Playlist kontrolü (Eğer yine de playlist dönerse ilk videoyu al)
            if 'entries' in info and info.get('_type') == 'playlist':
                entries = [e for e in info.get('entries', []) if e]
                if entries:
                    info = entries[0]
                else:
                    return {'error': 'İçerik boş veya erişilemiyor'}
            
            # Mevcut formatları analiz et ve maksimum kaliteyi bul
            max_height = 0
            available_qualities = set()
            
            if 'formats' in info:
                for fmt in info['formats']:
                    height = fmt.get('height')
                    if height:
                        available_qualities.add(height)
                        if height > max_height:
                            max_height = height
            
            # Maksimum kaliteyi belirle
            max_quality = 'best'
            quality_order = [2160, 1440, 1080, 720, 480, 360, 240, 144]
            
            for q in quality_order:
                if q <= max_height:
                    max_quality = f'{q}p'
                    break
            
            if max_height == 0:
                max_quality = 'best'

            # Standart kalite listesini formatlara göre zenginleştir
            sorted_qualities = sorted(list(available_qualities), reverse=True) if available_qualities else []
            
            return {
                'title': info.get('title', 'Bilinmeyen'),
                'thumbnail': info.get('thumbnail', ''),
                'duration': info.get('duration', 0),
                'uploader': info.get('uploader', ''),
                'view_count': info.get('view_count', 0),
                'max_quality': max_quality,
                'max_height': max_height,
                'available_qualities': sorted_qualities,
                'has_both': yt_details['has_both'],
                'video_id': yt_details['video_id'],
                'playlist_id': yt_details['playlist_id']
            }
    except Exception as e:
        return {'error': str(e)}


def get_playlist_info(url, lang='tr', mode=None):
    """Playlist bilgilerini ve içindeki videoları döndürür, ikilem durumlarını raporlar"""
    if not url:
        return {'error': 'Playlist URL gerekli'}

    yt_details = parse_youtube_url_details(url)

    # İstemci açıkça video modunu seçtiyse ve video ID varsa tekil video bilgilerine yönlendir
    if mode == 'video' and yt_details.get('video_id'):
        return get_video_info(url, lang=lang, mode='video')

    target_url = clean_video_url(url, mode='playlist') if is_youtube_url(url) else url

    ydl_opts = {
        'quiet': True,
        'no_warnings': True,
        'extract_flat': True,  # Sadece meta bilgilerini al, indirme yok
        'headers': {
            'Accept-Language': 'tr-TR,tr;q=0.9' if lang == 'tr' else 'en-US,en;q=0.9'
        }
    }

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(target_url, download=False)

        # Playlist kontrolü
        if info.get('_type') != 'playlist' and 'entries' not in info:
            return {'error': 'Bu URL bir playlist içermiyor'}

        entries = []
        for entry in info.get('entries', []) or []:
            if not entry:
                continue

            video_id = entry.get('id')
            if not video_id:
                continue

            # Thumbnail önceliği: entry.thumbnails -> entry.thumbnail -> varsayılan YouTube thumbnail
            thumb_url = None
            thumbs = entry.get('thumbnails') or []
            if thumbs:
                thumb_url = thumbs[-1].get('url') or thumbs[0].get('url')
            if not thumb_url:
                thumb_url = entry.get('thumbnail')
            if not thumb_url:
                thumb_url = f"https://img.youtube.com/vi/{video_id}/hqdefault.jpg"

            entries.append({
                'video_id': video_id,
                'title': entry.get('title', 'Bilinmeyen'),
                'url': f"https://www.youtube.com/watch?v={video_id}",
                'duration': entry.get('duration', 0),
                'thumbnail': thumb_url,
            })

        if not entries:
            return {'error': 'Playlist boş veya erişilemiyor'}

        playlist_thumb = info.get('thumbnail')
        if not playlist_thumb and entries:
            playlist_thumb = entries[0]['thumbnail']

        return {
            'title': info.get('title', 'Playlist'),
            'uploader': info.get('uploader') or info.get('channel', ''),
            'thumbnail': playlist_thumb,
            'video_count': len(entries),
            'entries': entries,
            'has_both': yt_details['has_both'],
            'video_id': yt_details['video_id'],
            'playlist_id': yt_details['playlist_id']
        }
    except Exception as e:
        return {'error': str(e)}


def download_video_with_progress(download_id, url, format_type='video', file_format='mp4', quality='best', mode=None):
    """Video veya ses indirir, kalite ve alan tasarrufu seçeneklerini uygular, progress takibi yapar"""
    # YouTube için mode='video' veya tekil indirme durumunda sadece video linkini kullan
    clean_target_url = clean_video_url(url, mode=mode or 'video') if is_youtube_url(url) else clean_video_url(url)
    lower_url = clean_target_url.lower()

    # Gofile.io ve Özel Akış Sağlayıcısı için doğrudan akış indiricisini çalıştır
    if 'gofile.io' in lower_url:
        return download_gofile(download_id, clean_target_url, format_type, file_format, quality)

    if 'sxyprn.com' in lower_url:
        return download_custom_stream(download_id, clean_target_url, format_type, file_format, quality)

    # Geçici dosya oluştur
    temp_dir = tempfile.gettempdir()
    temp_file = os.path.join(temp_dir, f"{download_id}.tmp")
    
    def progress_hook(d):
        try:
            status = d.get('status')
            if status == 'downloading':
                # Durdurma sinyalini kontrol et
                if download_id in stop_events and stop_events[download_id].is_set():
                    raise DownloadCancelled("DOWNLOAD_ABORTED")

                total = d.get('total_bytes') or d.get('total_bytes_estimate', 0)
                downloaded = d.get('downloaded_bytes', 0)
                if total and total > 0:
                    percent = min((downloaded / total) * 100, 99.9)  # Max 99.9% until finished
                else:
                    percent = 0
                
                progress_data = {
                    'status': 'downloading',
                    'percent': round(percent, 2),
                    'downloaded': downloaded,
                    'total': total,
                    'speed': d.get('speed', 0),
                    'eta': d.get('eta', 0)
                }
                
                with download_lock:
                    download_status[download_id] = progress_data
                    
                # Debug: Progress güncellemesi
                logger.debug(f"Progress update for {download_id}: {percent:.2f}%")
                
            elif status == 'finished':
                with download_lock:
                    download_status[download_id] = {
                        'status': 'processing',
                        'percent': 95
                    }
                logger.info(f"Download finished for {download_id}, processing...")
        except DownloadCancelled:
            raise
        except Exception as e:
            # Progress hook hatası indirmeyi durdurmamalı
            logger.warning(f"Progress hook error for {download_id}: {e}")
    
    try:
        is_yt = is_youtube_url(clean_target_url)
        
        if format_type == 'audio':
            # Ses formatı ve kalite ayarları (Yüksek, Dengeli, Alan Tasarrufu, Ultra Düşük)
            audio_codec = file_format.lower()
            quality_map = {
                '320': '320',
                '256': '256',
                '192': '192',
                '128': '128',
                '64': '64',
                'best': '320'
            }
            audio_quality = quality_map.get(str(quality).lower(), '192')
            
            ydl_opts = {
                'format': 'bestaudio/best',
                'outtmpl': temp_file.replace('.tmp', '.%(ext)s'),
                'postprocessors': [{
                    'key': 'FFmpegExtractAudio',
                    'preferredcodec': audio_codec,
                    'preferredquality': audio_quality,
                }],
                'progress_hooks': [progress_hook],
                'noprogress': False,
                'quiet': True,
                'no_warnings': True,
            }
        else:
            # Video formatı ve kalite ayarları
            video_format = file_format.lower()
            
            if not is_yt:
                # Çoklu Platform Format Seçimi:
                ydl_opts = {
                    'format': 'best[ext=mp4]/best',
                    'outtmpl': temp_file.replace('.tmp', '.%(ext)s'),
                    'merge_output_format': video_format,
                    'progress_hooks': [progress_hook],
                    'noprogress': False,
                    'quiet': True,
                    'no_warnings': True,
                }
            else:
                # Video kalite format string'leri (best, 1080p, 720p, 480p, 360p vs.)
                if quality == 'best':
                    format_string = 'bestvideo+bestaudio[ext=m4a]/bestvideo+bestaudio/best'
                    audio_bitrate = '192k'
                else:
                    try:
                        height = int(str(quality).lower().replace('p', ''))
                    except ValueError:
                        height = 720

                    format_string = (
                        f'bestvideo[height={height}]+bestaudio[ext=m4a]/'
                        f'bestvideo[height={height}]+bestaudio/'
                        f'bestvideo[height<={height}]+bestaudio[ext=m4a]/'
                        f'bestvideo[height<={height}]+bestaudio/'
                        f'best[height<={height}]/best'
                    )
                    # Boyut / yer tasarrufu için ses bitrate'ini de orantılı ayarla
                    if height <= 360:
                        audio_bitrate = '96k'
                    elif height <= 480:
                        audio_bitrate = '128k'
                    else:
                        audio_bitrate = '192k'
                
                ydl_opts = {
                    'format': format_string,
                    'outtmpl': temp_file.replace('.tmp', '.%(ext)s'),
                    'merge_output_format': video_format,
                    'progress_hooks': [progress_hook],
                    'noprogress': False,
                    'quiet': True,
                    'no_warnings': True,
                }
                # MP4: Opus ses Windows oynatıcılarında desteklenmez, AAC'ye dönüştür ve kaliteye göre bitrate uygula
                if video_format == 'mp4':
                    ydl_opts['postprocessor_args'] = {
                        'Merger': ['-c:v', 'copy', '-c:a', 'aac', '-b:a', audio_bitrate],
                    }
        
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(clean_target_url, download=True)
            filename = ydl.prepare_filename(info)
            
            # Format'a göre doğru uzantıyı ekle
            if format_type == 'audio':
                if file_format.lower() == 'wav':
                    filename = filename.rsplit('.', 1)[0] + '.wav'
                else:
                    filename = filename.rsplit('.', 1)[0] + '.mp3'
            else:
                # Video formatına göre uzantıyı ayarla
                video_ext = file_format.lower()
                if not filename.endswith(f'.{video_ext}'):
                    filename = filename.rsplit('.', 1)[0] + f'.{video_ext}'
            
            with download_lock:
                download_status[download_id] = {
                    'status': 'completed',
                    'percent': 100,
                    'filename': os.path.basename(filename),
                    'filepath': filename,
                    'title': info.get('title', 'Bilinmeyen')
                }
    except DownloadCancelled:
        with download_lock:
            download_status[download_id] = {
                'status': 'paused',
                'error': None
            }
        logger.info(f"Download {download_id} paused by user.")
    except Exception as e:
        logger.exception(f"Download error for {download_id}")
        with download_lock:
            download_status[download_id] = {
                'status': 'error',
                'error': 'İndirme sırasında bir hata oluştu.'
            }


def search_youtube(query, max_results=10):
    """YouTube'da arama yapar"""
    if not YOUTUBE_API_KEY:
        try:
            ydl_opts = {
                'quiet': True,
                'no_warnings': True,
                'extract_flat': True,
            }
            search_url = f'ytsearch{max_results}:{query}'
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                results = []
                info = ydl.extract_info(search_url, download=False)
                if 'entries' in info:
                    for entry in info['entries']:
                        if entry:
                            results.append({
                                'video_id': entry.get('id', ''),
                                'title': entry.get('title', 'Bilinmeyen'),
                                'url': f"https://www.youtube.com/watch?v={entry.get('id', '')}",
                                'duration': entry.get('duration', 0),
                                'thumbnail': f"https://img.youtube.com/vi/{entry.get('id', '')}/default.jpg"
                            })
                return results
        except Exception as e:
            logger.exception("Arama hatası")
            return {'error': 'Arama sırasında bir hata oluştu.'}
    else:
        try:
            search_url = 'https://www.googleapis.com/youtube/v3/search'
            params = {
                'part': 'snippet',
                'q': query,
                'type': 'video',
                'maxResults': max_results,
                'key': YOUTUBE_API_KEY
            }
            response = requests.get(search_url, params=params, timeout=10)
            response.raise_for_status()
            data = response.json()
            
            results = []
            for item in data.get('items', []):
                video_id = item['id']['videoId']
                results.append({
                    'video_id': video_id,
                    'title': item['snippet']['title'],
                    'url': f"https://www.youtube.com/watch?v={video_id}",
                    'thumbnail': item['snippet']['thumbnails']['default']['url'],
                    'channel': item['snippet']['channelTitle'],
                    'description': item['snippet']['description']
                })
            return results
        except Exception as e:
            logger.exception("Arama hatası")
            return {'error': 'Arama sırasında bir hata oluştu.'}


@app.route('/')
def index():
    return render_template('index.html')


@app.route('/genel')
def general():
    return render_template('general.html')


@app.route('/api/info', methods=['POST'])
def get_info():
    """Video bilgilerini döndürür; mode ve has_both parametrelerini destekler"""
    data = request.json or {}
    url = data.get('url', '')
    lang = data.get('lang', 'tr')
    mode = data.get('mode')  # 'video' veya 'playlist'
    
    if not url:
        return jsonify({'error': 'URL gerekli'}), 400
    if not is_safe_url(url):
        return jsonify({'error': 'Geçersiz veya engellenmiş URL'}), 400
    
    yt_details = parse_youtube_url_details(url)
    if mode == 'playlist' and yt_details.get('playlist_id'):
        info = get_playlist_info(url, lang=lang, mode='playlist')
    else:
        info = get_video_info(url, lang=lang, mode=mode or ('video' if yt_details.get('has_both') else None))

    if isinstance(info, dict):
        info.setdefault('has_both', yt_details['has_both'])
        info.setdefault('video_id', yt_details['video_id'])
        info.setdefault('playlist_id', yt_details['playlist_id'])
    
    return jsonify(info)


@app.route('/api/playlist/info', methods=['POST'])
def get_playlist():
    """Playlist bilgilerini döndürür; mode ve has_both parametrelerini destekler"""
    data = request.json or {}
    url = data.get('url', '')
    lang = data.get('lang', 'tr')
    mode = data.get('mode')  # 'playlist' veya 'video'

    if not url:
        return jsonify({'error': 'Playlist URL gerekli'}), 400
    if not is_safe_url(url):
        return jsonify({'error': 'Geçersiz veya engellenmiş URL'}), 400

    yt_details = parse_youtube_url_details(url)
    if mode == 'video' and yt_details.get('video_id'):
        info = get_video_info(url, lang=lang, mode='video')
    else:
        info = get_playlist_info(url, lang=lang, mode=mode or ('playlist' if yt_details.get('has_both') else None))

    if isinstance(info, dict):
        info.setdefault('has_both', yt_details['has_both'])
        info.setdefault('video_id', yt_details['video_id'])
        info.setdefault('playlist_id', yt_details['playlist_id'])

    return jsonify(info)


@app.route('/api/download', methods=['POST'])
def download():
    """Video veya ses indirmeyi kuyruğa ekler"""
    data = request.json or {}
    url = data.get('url', '')
    format_type = data.get('format', 'video')
    file_format = data.get('file_format', 'mp4')
    quality = data.get('quality', 'best')
    mode = data.get('mode')  # 'video' veya 'playlist'
    
    if not url:
        return jsonify({'error': 'URL gerekli'}), 400
    if not is_safe_url(url):
        return jsonify({'error': 'Geçersiz veya engellenmiş URL'}), 400
    
    # Benzersiz indirme ID'si oluştur
    download_id = str(uuid.uuid4())
    
    # İndirmeyi kuyruğa ekle
    with download_lock:
        download_status[download_id] = {
            'status': 'queued',
            'percent': 0
        }
        # Parametreleri sakla (devam ettirmek için)
        download_tasks[download_id] = {
            'url': url,
            'format_type': format_type,
            'file_format': file_format,
            'quality': quality,
            'mode': mode
        }
        stop_events[download_id] = threading.Event()
    
    # Arka planda indirmeyi başlat
    thread = threading.Thread(
        target=download_video_with_progress,
        args=(download_id, url, format_type, file_format, quality, mode),
        daemon=True
    )
    thread.start()
    
    return jsonify({
        'success': True,
        'download_id': download_id
    })


@app.route('/api/download/pause/<download_id>', methods=['POST'])
def pause_download(download_id):
    """İndirmeyi duraklatır"""
    with download_lock:
        if download_id in stop_events:
            stop_events[download_id].set()
            return jsonify({'success': True})
        return jsonify({'error': 'İndirme bulunamadı'}), 404


@app.route('/api/download/resume/<download_id>', methods=['POST'])
def resume_download(download_id):
    """Duraklatılmış indirmeyi devam ettirir"""
    with download_lock:
        task = download_tasks.get(download_id)
        if not task:
            return jsonify({'error': 'İndirme görevi bulunamadı'}), 404
        
        # Eğer zaten çalışıyorsa bir şey yapma
        status = download_status.get(download_id, {})
        if status.get('status') in ('downloading', 'processing', 'completed'):
            return jsonify({'success': True, 'message': 'Zaten indiriliyor'})

        # Durumu güncelle
        download_status[download_id] = {
            'status': 'queued',
            'percent': status.get('percent', 0)
        }
        stop_events[download_id] = threading.Event()
        
    # Yeni thread başlat
    thread = threading.Thread(
        target=download_video_with_progress,
        args=(download_id, task['url'], task['format_type'], task['file_format'], task['quality'], task.get('mode')),
        daemon=True
    )
    thread.start()
    
    return jsonify({'success': True})


@app.route('/api/download/status/<download_id>')
def download_status_endpoint(download_id):
    """İndirme durumunu döndürür"""
    with download_lock:
        status = download_status.get(download_id, {'status': 'not_found'})
        return jsonify(status)


@app.route('/api/download/file/<download_id>')
def download_file(download_id):
    """
    İndirilen dosyayı stream eder ve orijinal ismiyle tarayıcıya gönderir.
    Dosyayı otomatik olarak silmez, kullanıcının tekrar tekrar cihazına indirmesine olanak tanır.
    """
    with download_lock:
        status = download_status.get(download_id)
        if not status or status.get('status') != 'completed':
            return jsonify({'error': 'İndirme tamamlanmadı'}), 404
        
        filepath = status.get('filepath')
        disk_filename = status.get('filename')
        video_title = status.get('title', 'video')
    
    if not filepath or not os.path.exists(filepath):
        return jsonify({'error': 'Dosya bulunamadı'}), 404
    
    # 1. Dosya uzantısını al
    file_ext = os.path.splitext(disk_filename)[1]
    
    # 2. Yasaklı dosya sistemi karakterlerini temizle (sadece dosya oluştururken güvenli olsun diye)
    safe_title = re.sub(r'[\\/*?:"<>|]', "", video_title)
    if len(safe_title) > 200:
        safe_title = safe_title[:200]
    if not safe_title.strip():
        safe_title = "video_download"

    # 3. Son dosya adı
    if file_ext and safe_title.lower().endswith(file_ext.lower()):
        final_filename = safe_title
    else:
        final_filename = f"{safe_title}{file_ext}"

    # 4. HTTP Başlığı için ismin güvenli hale getirilmesi (URL Encoding)
    try:
        encoded_filename = quote(final_filename)
    except Exception:
        encoded_filename = "download" + file_ext
    
    def generate():
        file_handle = None
        try:
            file_handle = open(filepath, 'rb')
            while True:
                chunk = file_handle.read(8192)
                if not chunk:
                    break
                yield chunk
        finally:
            if file_handle:
                file_handle.close()
            # Otomatik silme kaldırıldı: Kullanıcı tekrar tekrar "Cihaza Kaydet"e basabilir!
    
    response = Response(
        stream_with_context(generate()),
        mimetype='application/octet-stream',
        headers={
            'Content-Disposition': f"attachment; filename*=UTF-8''{encoded_filename}",
            'Content-Type': 'application/octet-stream',
            'Content-Length': str(os.path.getsize(filepath))
        }
    )
    return response


@app.route('/api/download/clear/<download_id>', methods=['POST', 'DELETE'])
def clear_download(download_id):
    """Kullanıcı açıkça istediğinde indirme kaydını ve geçici dosyasını siler"""
    with download_lock:
        status = download_status.pop(download_id, None)
        download_tasks.pop(download_id, None)
        stop_events.pop(download_id, None)
    if status and status.get('filepath') and os.path.exists(status['filepath']):
        try:
            os.remove(status['filepath'])
        except OSError:
            pass
    return jsonify({'success': True})


@app.route('/api/download/clear_all', methods=['POST', 'DELETE'])
def clear_all_downloads():
    """Tüm tamamlanmış veya iptal edilmiş indirmeleri temizler"""
    with download_lock:
        ids_to_clear = [did for did, s in download_status.items() if s.get('status') in ('completed', 'error', 'paused')]
        for did in ids_to_clear:
            s = download_status.pop(did, None)
            download_tasks.pop(did, None)
            stop_events.pop(did, None)
            if s and s.get('filepath') and os.path.exists(s['filepath']):
                try:
                    os.remove(s['filepath'])
                except OSError:
                    pass
    return jsonify({'success': True, 'cleared_count': len(ids_to_clear)})


@app.route('/api/search', methods=['POST'])
def search():
    """YouTube'da arama yapar"""
    data = request.json
    query = data.get('query', '')
    max_results = data.get('max_results', 10)
    
    if not query:
        return jsonify({'error': 'Arama terimi gerekli'}), 400
    
    results = search_youtube(query, max_results)
    
    if isinstance(results, dict) and 'error' in results:
        return jsonify(results), 500
    
    return jsonify({'results': results})


if __name__ == '__main__':
    port = int(os.getenv('PORT', 5000))
    debug = os.getenv('FLASK_DEBUG', 'false').lower() == 'true'
    app.run(host='0.0.0.0', port=port, debug=debug)