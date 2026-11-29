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
from urllib.parse import urlparse, parse_qs, quote, urlencode, urlunparse, urljoin
from collections import defaultdict
import logging
import ipaddress
import socket
import hashlib
import math
import subprocess
import zipfile
import shutil
import glob
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

try:
    from curl_cffi import requests as cffi_requests
    HAS_CURL_CFFI = True
except ImportError:
    cffi_requests = None
    HAS_CURL_CFFI = False

# Ses ve video senkronizasyon kalkanı (A/V Sync Shield)
AV_SYNC_POSTPROCESSOR_ARGS = {
    'Merger': [
        '-c:v', 'copy',
        '-c:a', 'aac',
        '-b:a', '192k',
        '-af', 'aresample=async=1000:min_hard_comp=0.100000:first_pts=0',
        '-avoid_negative_ts', 'make_zero',
        '-fflags', '+genpts+discardcorrupt'
    ],
    'FFmpegVideoRemuxer': [
        '-c:v', 'copy',
        '-c:a', 'copy',
        '-avoid_negative_ts', 'make_zero',
        '-fflags', '+genpts+discardcorrupt'
    ]
}

AV_SYNC_DOWNLOADER_ARGS = {
    'ffmpeg_i': [
        '-reconnect', '1',
        '-reconnect_streamed', '1',
        '-reconnect_delay_max', '5',
        '-fflags', '+genpts+discardcorrupt'
    ]
}

# Logger yapılandırması
logging.basicConfig(level=logging.INFO, format='[%(asctime)s] %(levelname)s: %(message)s')
logger = logging.getLogger('downloader')

app = Flask(__name__)


def get_bind_host():
    """Sunucunun bağlanacağı adres. Varsayılan 0.0.0.0 (yerel ağdaki cihazlar erişebilsin); HOST env ile değiştirilebilir."""
    return (os.getenv('HOST') or '0.0.0.0').strip() or '0.0.0.0'


def is_unspecified_host(host):
    """HOST tüm arayüzleri bağlıyor mu ('', '::', '[::]', '0.0.0.0', '0:0:0:0:0:0:0:0' ...)."""
    h = (host or '').strip()
    if h.startswith('[') and h.endswith(']'):
        h = h[1:-1]
    if not h:
        return True
    try:
        return ipaddress.ip_address(h).is_unspecified
    except ValueError:
        return False


_PRIVATE_NETWORKS = [ipaddress.ip_network(n) for n in (
    '127.0.0.0/8', '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '169.254.0.0/16',
    '::1/128', 'fc00::/7', 'fe80::/10')]


def _is_private_or_loopback_ip(value):
    """IP loopback, özel ağ (RFC1918), link-local veya ULA (fc00::/7) mı."""
    try:
        ip = ipaddress.ip_address((value or '').strip().strip('[]'))
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return any(ip in net for net in _PRIVATE_NETWORKS)


_LOCAL_ORIGIN_HOST_RE = (r'(?:localhost|127\.0\.0\.1|\[::1\]|10(?:\.\d{1,3}){3}|192\.168(?:\.\d{1,3}){2}'
                         r'|172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2}|169\.254(?:\.\d{1,3}){2})')


def _local_origin_regex():
    port = re.escape(os.getenv('PORT', '5000'))
    return r'^https?://' + _LOCAL_ORIGIN_HOST_RE + ':' + port + '$'


def _extra_cors_origins():
    extra = []
    for o in (os.getenv('CORS_ORIGINS') or '').split(','):
        o = o.strip().rstrip('/')
        if o and o != '*' and o not in extra:
            extra.append(o)
    return extra


def get_cors_origins():
    """CORS için izinli origin kuralları: localhost/127.0.0.1 ve özel ağ IP literal'i origin'leri (PORT env portu, regex) + isteğe bağlı CORS_ORIGINS (virgülle)."""
    return [_local_origin_regex()] + _extra_cors_origins()


def is_origin_allowed(origin):
    """Origin başlığı CORS kurallarına uyuyor mu."""
    origin = (origin or '').strip().rstrip('/')
    if not origin:
        return False
    return bool(re.match(_local_origin_regex(), origin)) or origin in _extra_cors_origins()


def _env_list(name):
    return [x.strip().lower() for x in (os.getenv(name) or '').split(',') if x.strip()]


def is_host_allowed(host_header):
    """Host başlığı (DNS rebinding savunması): localhost, özel IP literal'i, tek etiketli ad, *.local/.lan/.home.arpa veya ALLOWED_HOSTS. Port karşılaştırılmaz."""
    try:
        hostname = urlparse('//' + (host_header or '').strip()).hostname
    except ValueError:
        return False
    if not hostname:
        return False
    hostname = hostname.lower().rstrip('.')
    if not hostname:
        return False
    if hostname == 'localhost' or hostname.endswith('.localhost'):
        return True
    try:
        ipaddress.ip_address(hostname)
        if _is_private_or_loopback_ip(hostname):
            return True
    except ValueError:
        if '.' not in hostname:
            return True
        if hostname.endswith(('.local', '.lan', '.home.arpa')):
            return True
    for allowed in _env_list('ALLOWED_HOSTS'):
        try:
            allowed = urlparse('//' + allowed).hostname or allowed
        except ValueError:
            pass
        if hostname == allowed.rstrip('.'):
            return True
    return False


@app.before_request
def enforce_local_access():
    """Erişim kontrolü: yalnızca yerel/özel ağ istemcileri, güvenilir Host, çapraz-site durum değiştiren isteklerin engeli."""
    if os.getenv('ALLOW_PUBLIC_CLIENTS', '').strip() != '1':
        # X-Forwarded-For'a güvenilmez; yalnızca doğrudan bağlantı adresi.
        if not _is_private_or_loopback_ip(request.remote_addr or ''):
            return jsonify({'error': 'Erişim engellendi'}), 403
    if not is_host_allowed(request.host):
        return jsonify({'error': 'Geçersiz Host başlığı'}), 403
    if request.method not in ('GET', 'HEAD', 'OPTIONS'):
        origin = request.headers.get('Origin')
        if origin:
            same_host = urlparse(origin).netloc.lower() == (request.host or '').lower()
            if not (same_host or is_origin_allowed(origin)):
                return jsonify({'error': 'Geçersiz Origin'}), 403


CORS(app, origins=get_cors_origins())
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024  # 16 MB payload sınırı

# İndirme durumları ve kuyruğu
download_queue = {}
download_status = {}
download_tasks = {}  # İndirme parametrelerini saklar
stop_events = {}     # İndirmeyi durdurmak için sinyaller
download_lock = threading.Lock()

# YouTube Data API v3 için (opsiyonel - arama için)
YOUTUBE_API_KEY = os.getenv('YOUTUBE_API_KEY', '')


SNIFF_MAX_BYTES = 3 * 1024 * 1024  # sniffer sayfa gövdesi üst sınırı
DEFAULT_MAX_DOWNLOAD_MB = 4096


def _read_max_download_mb():
    """MAX_DOWNLOAD_MB env değerini okur (MB). 0 = sınırsız; geçersiz/negatif değerde varsayılan kullanılır."""
    raw = (os.getenv('MAX_DOWNLOAD_MB') or '').strip()
    if not raw:
        return DEFAULT_MAX_DOWNLOAD_MB
    try:
        mb = int(raw)
    except ValueError:
        return DEFAULT_MAX_DOWNLOAD_MB
    return mb if mb >= 0 else DEFAULT_MAX_DOWNLOAD_MB


MAX_DOWNLOAD_MB = _read_max_download_mb()
# İndirme dosya boyutu üst sınırı (bayt); None = sınırsız
MAX_DOWNLOAD_BYTES = MAX_DOWNLOAD_MB * 1024 * 1024 if MAX_DOWNLOAD_MB > 0 else None


def _exceeds_download_limit(num_bytes):
    """Bayt sayısı indirme sınırını aşıyor mu (sınır kapalıysa hep False)."""
    limit = MAX_DOWNLOAD_BYTES
    return limit is not None and (num_bytes or 0) > limit
MAX_CONCURRENT_DOWNLOADS = 3
download_slots = threading.BoundedSemaphore(MAX_CONCURRENT_DOWNLOADS)


def _ip_blocked(ip):
    """IP adresi iç ağ / yerel / ayrılmış bir aralıktaysa True döner (CGNAT 100.64/10 ve 0.0.0.0 dahil)."""
    try:
        if isinstance(ip, str):
            ip = ipaddress.ip_address(ip.split('%')[0])
        if ip.version == 6:
            # IPv4 gömülü IPv6 biçimleri: ::ffff:a.b.c.d, 6to4 (2002::/16), NAT64 (64:ff9b::/96)
            if ip.ipv4_mapped is not None:
                ip = ip.ipv4_mapped
            elif ip.sixtofour is not None:
                ip = ip.sixtofour
            elif ip in ipaddress.ip_network('64:ff9b::/96'):
                ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        return bool(
            not ip.is_global
            or ip.is_loopback or ip.is_private or ip.is_link_local
            or ip.is_reserved or ip.is_multicast or ip.is_unspecified
        )
    except ValueError:
        return True  # çözümlenemeyen adres: güvenli tarafta kal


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
            if _ip_blocked(sockaddr[0]):
                return False
        return True
    except Exception:
        return False


class UnsafeURLError(requests.exceptions.RequestException):
    """İstek zincirinde güvenli olmayan bir URL/IP'ye rastlandı."""


class _BlockedPeerError(OSError):
    pass


def _has_blocked_peer(exc):
    """Hata zincirinde (__cause__/__context__/args/reason) _BlockedPeerError var mı."""
    seen = set()
    stack = [exc]
    while stack:
        e = stack.pop()
        if not isinstance(e, BaseException) or id(e) in seen:
            continue
        seen.add(id(e))
        if isinstance(e, _BlockedPeerError):
            return True
        stack.extend((e.__cause__, e.__context__, getattr(e, 'reason', None)))
        stack.extend(x for x in getattr(e, 'args', ()) if isinstance(x, BaseException))
    return False


def _verify_connected_peer(sock):
    """Bağlantı kurulduktan sonra gerçek peer IP'yi doğrular (DNS rebinding azaltımı)."""
    try:
        peer = sock.getpeername()[0]
    except OSError:
        return
    if _ip_blocked(peer):
        try:
            sock.close()
        except OSError:
            pass
        raise _BlockedPeerError('BLOCKED_PEER: bağlantı engellenmiş bir IP adresine kuruldu')


class _SafeHTTPConnection(HTTPConnection):
    def _new_conn(self):
        sock = super()._new_conn()
        _verify_connected_peer(sock)
        return sock


class _SafeHTTPSConnection(HTTPSConnection):
    def _new_conn(self):
        # TLS el sıkışması bu soket üzerinde bundan sonra yapılır; SNI/sertifika doğrulaması
        # hostname ile normal şekilde çalışır (IP'ye pinleme yapılmaz).
        sock = super()._new_conn()
        _verify_connected_peer(sock)
        return sock


class _SafeHTTPPool(HTTPConnectionPool):
    ConnectionCls = _SafeHTTPConnection


class _SafeHTTPSPool(HTTPSConnectionPool):
    ConnectionCls = _SafeHTTPSConnection


class _SafeAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {'http': _SafeHTTPPool, 'https': _SafeHTTPSPool}


_REDIRECT_CODES = (301, 302, 303, 307, 308)


def _next_redirect_headers(headers, old_url, new_url):
    """Host değişirse kimlik bilgisi taşıyan başlıkları düşür."""
    if (urlparse(old_url).hostname or '').lower() != (urlparse(new_url).hostname or '').lower():
        return {k: v for k, v in headers.items() if k.lower() not in ('authorization', 'cookie', 'proxy-authorization')}
    return headers


def safe_request(method, url, max_redirects=5, session=None, **kw):
    """
    SSRF-güvenli istek: yönlendirmeleri elle takip eder, her adımda is_safe_url uygular ve
    TCP bağlantısı kurulduktan sonra peer IP'yi doğrular.
    Bilinen limitler: HTTP(S)_PROXY kullanılıyorsa peer kontrolü proxy'ye uygulanır (hedef IP'ye değil);
    bağlantı havuzundaki yeniden kullanılan bir bağlantı için peer kontrolü yeniden yapılmaz;
    is_safe_url ile bağlantı arasında DNS cevabı değişirse yalnızca peer kontrolü yakalar.
    """
    kw.pop('allow_redirects', None)
    own_session = session is None
    sess = requests.Session() if own_session else session
    # Dışarıdan verilen oturumda güvenli adapter zaten bağlıysa tekrar mount etme
    if not (isinstance(sess.adapters.get('http://'), _SafeAdapter)
            and isinstance(sess.adapters.get('https://'), _SafeAdapter)):
        adapter = _SafeAdapter()
        sess.mount('http://', adapter)
        sess.mount('https://', adapter)
    headers = dict(kw.pop('headers', None) or {})
    current = url
    try:
        for _ in range(max_redirects + 1):
            if not is_safe_url(current):
                raise UnsafeURLError(f'Güvenli olmayan URL engellendi: {current}')
            try:
                resp = sess.request(method, current, headers=headers, allow_redirects=False, **kw)
            except requests.exceptions.ConnectionError as e:
                if _has_blocked_peer(e) or 'BLOCKED_PEER' in str(e):
                    raise UnsafeURLError('Engellenmiş IP adresine bağlantı reddedildi') from e
                raise
            location = resp.headers.get('Location')
            if resp.status_code in _REDIRECT_CODES and location:
                nxt = urljoin(current, location)
                resp.close()
                headers = _next_redirect_headers(headers, current, nxt)
                if resp.status_code in (301, 302, 303) and method.upper() not in ('GET', 'HEAD'):
                    # Tarayıcı davranışı: POST -> GET, gövdeyi at
                    method = 'GET'
                    for k in ('data', 'json', 'files'):
                        kw.pop(k, None)
                current = nxt
                continue
            return resp
        raise requests.exceptions.TooManyRedirects(f'Çok fazla yönlendirme (>{max_redirects})')
    finally:
        if own_session:
            # Kullanımdaki (akışlı) bağlantılar havuzda olmadığından yalnızca boştaki bağlantılar kapanır
            sess.close()


def safe_get(url, max_redirects=5, **kw):
    """SSRF-güvenli requests.get karşılığı (bkz. safe_request)."""
    return safe_request('GET', url, max_redirects=max_redirects, **kw)


def safe_cffi_get(sess, url, max_redirects=5, **kw):
    """curl_cffi oturumu için elle yönlendirme takibi; her adımda is_safe_url uygulanır.
    Not: curl_cffi için bağlantı sonrası peer IP kontrolü yoktur (yalnızca adım başı DNS kontrolü)."""
    kw.pop('allow_redirects', None)
    headers = dict(kw.pop('headers', None) or {})
    current = url
    for _ in range(max_redirects + 1):
        if not is_safe_url(current):
            raise UnsafeURLError(f'Güvenli olmayan URL engellendi: {current}')
        resp = sess.get(current, headers=headers, allow_redirects=False, **kw)
        location = resp.headers.get('Location')
        if resp.status_code in _REDIRECT_CODES and location:
            nxt = urljoin(current, location)
            headers = _next_redirect_headers(headers, current, nxt)
            current = nxt
            continue
        return resp
    raise requests.exceptions.TooManyRedirects(f'Çok fazla yönlendirme (>{max_redirects})')


def safe_cffi_post(sess, url, max_redirects=5, **kw):
    """curl_cffi POST için elle yönlendirme takibi; her adımda is_safe_url uygulanır.
    301/302/303 sonrası istek GET'e çevrilir ve gövde atılır; 307/308'de POST korunur."""
    kw.pop('allow_redirects', None)
    headers = dict(kw.pop('headers', None) or {})
    method = 'POST'
    current = url
    for _ in range(max_redirects + 1):
        if not is_safe_url(current):
            raise UnsafeURLError(f'Güvenli olmayan URL engellendi: {current}')
        if method == 'POST':
            resp = sess.post(current, headers=headers, allow_redirects=False, **kw)
        else:
            resp = sess.get(current, headers=headers, allow_redirects=False, timeout=kw.get('timeout'))
        location = resp.headers.get('Location')
        if resp.status_code in _REDIRECT_CODES and location:
            nxt = urljoin(current, location)
            headers = _next_redirect_headers(headers, current, nxt)
            if resp.status_code in (301, 302, 303):
                method = 'GET'
                kw = {k: v for k, v in kw.items() if k not in ('data', 'json', 'files')}
            current = nxt
            continue
        return resp
    raise requests.exceptions.TooManyRedirects(f'Çok fazla yönlendirme (>{max_redirects})')


def validate_input_url(url):
    """
    Girişte yt-dlp'ye verilecek URL için yönlendirme zincirini çözüp son URL'yi de doğrular.
    Dönüş: (True, None) veya (False, hata_mesajı).
    Sınırlama: yt-dlp indirme sırasında kendi içinde (extractor mantığı, iframe, API çağrıları) başka
    adreslere yönlenebilir ve kendi HTTP yığınını kullanır; bu ön kontrol onu kapsamaz.
    Ayrıca kontrol anındaki DNS cevabı ile yt-dlp'nin sonraki çözümlemesi farklı olabilir (TOCTOU).
    """
    if not is_safe_url(url):
        return False, 'Geçersiz veya engellenmiş URL'
    headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36'}
    try:
        resp = None
        try:
            resp = safe_request('HEAD', url, headers=headers, timeout=8)
            if resp.status_code in (405, 501):
                resp.close()
                resp = None
        except UnsafeURLError:
            raise
        except requests.exceptions.RequestException:
            resp = None
        if resp is None:
            resp = safe_request('GET', url, headers=headers, timeout=8, stream=True)
        final_url = resp.url
        resp.close()
        if not is_safe_url(final_url):
            return False, 'Geçersiz veya engellenmiş URL'
        return True, None
    except UnsafeURLError:
        return False, 'Geçersiz veya engellenmiş URL (yönlendirme)'
    except (requests.exceptions.Timeout, requests.exceptions.SSLError, requests.exceptions.ConnectionError) as e:
        # Fail-open: uygulama yerelde, tek kullanıcı için çalışıyor; meşru siteler yavaş, sertifika/bağlantı
        # açısından sorunlu olabilir ve ön doğrulama bunları engellememeli. SSRF koruması is_safe_url (giriş
        # URL'si) ile ve güvensiz yönlendirme / BLOCKED_PEER / UnsafeURLError durumlarındaki reddetmeyle sürer.
        if _has_blocked_peer(e) or 'BLOCKED_PEER' in str(e):
            return False, 'Geçersiz veya engellenmiş URL (yönlendirme)'
        logger.info(f'URL ön doğrulaması ağ hatası nedeniyle atlandı: {type(e).__name__}')
        return True, None
    except requests.exceptions.RequestException as e:
        logger.info(f'URL ön doğrulaması başarısız: {type(e).__name__}')
        return False, 'URL çözümlenemedi veya erişilemiyor'


def is_sxyprn_host(url):
    """URL'nin hostname'i sxyprn.com veya alt alan adı mı (yol/sorgu içindeki eşleşmeler sayılmaz)."""
    try:
        host = (urlparse((url or '').strip()).hostname or '').lower().rstrip('.')
    except ValueError:
        return False
    return host == 'sxyprn.com' or host.endswith('.sxyprn.com')


class DownloadTooLarge(Exception):
    """İndirme MAX_DOWNLOAD_BYTES sınırını aştı."""


def _size_limit_label(mb):
    if mb >= 1024 and mb % 1024 == 0:
        return f'{mb // 1024} GB'
    return f'{mb} MB'


SIZE_LIMIT_MESSAGE = (f'Boyut sınırı ({_size_limit_label(MAX_DOWNLOAD_MB)}) aşıldı'
                      if MAX_DOWNLOAD_MB > 0 else 'Dosya boyutu sınırı aşıldı')


def _cleanup_partial_downloads(download_id):
    """yt-dlp'nin bıraktığı yarım (.part/.ytdl) dosyalarını temizler."""
    try:
        base = os.path.join(tempfile.gettempdir(), glob.escape(str(download_id)))
        for path in glob.glob(base + '.*') + glob.glob(base + '-*'):
            name = os.path.basename(path).lower()
            if '.part' in name or name.endswith('.ytdl'):
                try:
                    os.remove(path)
                except OSError:
                    pass
    except Exception:
        pass


def build_ydl_opts(extra=None, download=False):
    """Ortak yt-dlp ayarları: kullanıcı/sistem yapılandırma dosyalarını yok say, indirmelerde boyut sınırı uygula."""
    opts = {'quiet': True, 'no_warnings': True, 'ignoreconfig': True}
    if download and MAX_DOWNLOAD_BYTES is not None:
        opts['max_filesize'] = MAX_DOWNLOAD_BYTES
    if extra:
        opts.update(extra)
    return opts


def _download_worker(*args):
    """İndirme thread'i: bittiğinde eşzamanlılık slotunu serbest bırakır."""
    try:
        download_video_with_progress(*args)
    finally:
        download_slots.release()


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


def format_file_size(bytes_val):
    """Bayt deerini okunabilir boyuta evirir (KB, MB, GB)"""
    if not bytes_val or bytes_val <= 0:
        return "0 B"
    num = float(bytes_val)
    for unit in ['B', 'KB', 'MB', 'GB', 'TB']:
        if num < 1024.0:
            return f"{num:.1f} {unit}".replace('.0 ', ' ')
        num /= 1024.0
    return f"{num:.1f} PB"


def fetch_gofile_contents_recursive(content_id, req_headers, current_rel_path="", visited_ids=None, depth=0):
    """
    Gofile klasrn ve alt klasrlerini recursive olarak tarar.
    Tm indirilebilir dosyalar relative path (klasor/dosya.mp4) bilgisiyle dndrr.
    """
    if visited_ids is None:
        visited_ids = set()
    if depth > 10 or content_id in visited_ids:
        return []
    visited_ids.add(content_id)

    try:
        res = requests.get(f'https://api.gofile.io/contents/{content_id}', headers=req_headers, timeout=15)
        res_data = res.json() if res.status_code in (200, 401) and res.text else {}
        if res.status_code == 401 or res_data.get('status') == 'error-notPremium':
            token = req_headers.get('Cookie', '').replace('accountToken=', '').strip()
            dyn_wt = get_gofile_wt_dynamic(token, req_headers.get('User-Agent'), GOFILE_LANGUAGE)
            req_headers['X-Website-Token'] = dyn_wt
            res = requests.get(f'https://api.gofile.io/contents/{content_id}', headers=req_headers, timeout=15)
            res_data = res.json() if res.status_code in (200, 401) and res.text else {}

        if res.status_code != 200 or res_data.get('status') != 'ok':
            return []

        data = res_data.get('data', {})
        if data.get('canAccess') is False:
            return []

        collected_files = []
        children = data.get('children', {})
        items = []
        if isinstance(children, dict):
            items = list(children.values())
        elif isinstance(children, list):
            items = children
        elif data.get('type') == 'file':
            items = [data]

        for item in items:
            item_type = item.get('type')
            item_name = item.get('name', f"item_{item.get('id', 'unknown')}")
            if item_type == 'file':
                rel_file_path = f"{current_rel_path}/{item_name}".lstrip('/') if current_rel_path else item_name
                collected_files.append({
                    'id': item.get('id'),
                    'name': item_name,
                    'path': rel_file_path,
                    'link': item.get('link'),
                    'size': item.get('size', 0),
                    'mimetype': item.get('mimetype', '')
                })
            elif item_type == 'folder':
                subfolder_id = item.get('id')
                subfolder_path = f"{current_rel_path}/{item_name}".lstrip('/') if current_rel_path else item_name
                sub_files = fetch_gofile_contents_recursive(subfolder_id, req_headers, subfolder_path, visited_ids, depth + 1)
                collected_files.extend(sub_files)

        return collected_files
    except Exception as e:
        logger.warning(f"Gofile recursive fetch error at {content_id}: {e}")
        return []


def get_gofile_info(url):
    """Gofile.io dosya ve oklu dosya/klasr bilgilerini gncel token ve wt gvenlik dorulamasyla alr"""
    try:
        match = re.search(r'gofile\.io/(?:d/|contents/)?([a-zA-Z0-9_-]+)', url)
        if not match:
            return {'error': 'Geerli bir Gofile.io balants bulunamad (rn: https://gofile.io/d/XXXXXX)'}
        content_id = match.group(1)

        headers = {
            'User-Agent': GOFILE_USER_AGENT,
            'Accept-Language': 'en-US,en;q=0.9',
        }

        # 1. Token alma (Environment variable veya yeni misafir hesab)
        token = os.getenv('GOFILE_API_TOKEN', '')
        if not token:
            acc_res = requests.post('https://api.gofile.io/accounts', headers=headers, timeout=10)
            if acc_res.status_code == 200:
                token = acc_res.json().get('data', {}).get('token', '')

        if not token:
            return {'error': 'Gofile misafir yetkilendirme jetonu (token) alnamad.'}

        # 2. X-Website-Token (wt) oluturma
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
            return {'error': f"Gofile API hatas (HTTP {res.status_code}): {res_data.get('status', 'Bilinmeyen durum')}"}

        if res_data.get('status') != 'ok':
            status_msg = res_data.get('status', 'Bilinmeyen hata')
            if status_msg == 'error-notFound':
                return {'error': 'Gofile ierii bulunamad veya silinmi.'}
            elif status_msg == 'error-passwordRequired':
                return {'error': 'Bu Gofile ierii ifrelidir.'}
            return {'error': f"Gofile hatas: {status_msg}"}

        data = res_data.get('data', {})
        if data.get('canAccess') is False:
            return {'error': 'Bu Gofile ieriine eriim izni bulunmuyor veya parola gereklidir.'}

        raw_files = []
        is_direct_file = (data.get('type') == 'file')
        content_name = data.get('name') or f'gofile_{content_id}'

        if is_direct_file:
            raw_files = [{
                'id': data.get('id'),
                'name': content_name,
                'path': content_name,
                'link': data.get('link'),
                'size': data.get('size', 0),
                'mimetype': data.get('mimetype', '')
            }]
        else:
            children = data.get('children', {})
            items = []
            if isinstance(children, dict):
                items = list(children.values())
            elif isinstance(children, list):
                items = children

            visited_ids = {content_id}
            for item in items:
                item_type = item.get('type')
                item_name = item.get('name', f"item_{item.get('id', 'unknown')}")
                if item_type == 'file':
                    raw_files.append({
                        'id': item.get('id'),
                        'name': item_name,
                        'path': item_name,
                        'link': item.get('link'),
                        'size': item.get('size', 0),
                        'mimetype': item.get('mimetype', '')
                    })
                elif item_type == 'folder':
                    sub_id = item.get('id')
                    sub_files = fetch_gofile_contents_recursive(sub_id, req_headers, item_name, visited_ids, 1)
                    raw_files.extend(sub_files)

        if not raw_files:
            return {'error': 'Gofile klasrnde indirilebilir dosya bulunamad.'}

        # 4. im akmas nleyici (Deduplication)
        used_paths = set()
        files = []
        for f in raw_files:
            p = f['path']
            base, ext = os.path.splitext(p)
            cnt = 1
            new_p = p
            while new_p in used_paths:
                new_p = f"{base}_{cnt}{ext}"
                cnt += 1
            used_paths.add(new_p)
            f['path'] = new_p
            files.append(f)

        total_size = sum(f.get('size', 0) for f in files)
        file_count = len(files)

        # 5. Tek dosya durumu (ZIP gerekmez, orijinal dosya dorudan indirilir)
        if file_count == 1:
            file_item = files[0]
            file_name = file_item['name']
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
                'is_folder': False,
                'file_count': 1,
                'files': files,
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

        # 6. oklu dosya durumu (Klasr veya birden fazla dosya -> Otomatik ZIP)
        human_size = format_file_size(total_size)
        display_title = f"{content_name} ({file_count} Dosya, {human_size})"
        return {
            'title': display_title,
            'folder_name': content_name,
            'file_size': total_size,
            'size': total_size,
            'is_gofile': True,
            'is_folder': True,
            'file_count': file_count,
            'files': files,
            'direct_link': None,
            'extension': 'zip',
            'ext': 'zip',
            'token': token,
            'thumbnail': '',
            'duration': 0,
            'uploader': 'Gofile.io (Klasr)',
            'view_count': 0,
            'max_quality': 'best',
            'available_qualities': []
        }
    except Exception as e:
        logger.exception("Gofile info error")
        return {'error': 'Gofile bilgileri alınırken bir hata oluştu.'}


def get_custom_stream_info(url):
    """Özel Akış Sağlayıcısı video bilgilerini ve doğrudan akış linkini çözer"""
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
    }
    try:
        r = safe_get(url, headers=headers, timeout=15)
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
            logger.warning(f"data-vnfo JSON parse error: {e}")
            return {'error': 'data-vnfo JSON çözümlenemedi.'}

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
        return {'error': 'Özel akış ayrıştırma hatası oluştu.'}


# Geriye dönük uyumluluk takma adı
get_sxy_info = get_custom_stream_info


def fix_media_sync_fast(filepath):
    """Kayıpsız (copy) hızlı remux ile moov atomunu başa taşır ve PTS/DTS zaman damgalarını hizalar."""
    if not filepath or not os.path.exists(filepath):
        return
    try:
        temp_fixed = filepath + ".fixed.mp4"
        cmd = [
            'ffmpeg', '-y', '-i', filepath,
            '-c', 'copy',
            '-movflags', '+faststart',
            '-avoid_negative_ts', 'make_zero',
            '-fflags', '+genpts+discardcorrupt',
            temp_fixed
        ]
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=25)
        if res.returncode == 0 and os.path.exists(temp_fixed) and os.path.getsize(temp_fixed) > 0:
            os.replace(temp_fixed, filepath)
            logger.info(f"AV Sync fast remux applied: {filepath}")
    except Exception as e:
        logger.warning(f"Fast remux skipped/failed: {e}")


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

    if not is_safe_url(direct_link):
        with download_lock:
            download_status[download_id] = {
                'status': 'error',
                'error': 'Geçersiz veya engellenmiş doğrudan akış bağlantısı.'
            }
        return

    try:
        response = safe_get(direct_link, headers=req_headers, stream=True, timeout=20)
        content_type = response.headers.get('Content-Type', '').lower()
        if 'text/html' in content_type or 'application/json' in content_type:
            raise ValueError(f"Geçersiz içerik tipi: {content_type} (Sunucu hata sayfası döndürdü)")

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
        if total_bytes and _exceeds_download_limit(total_bytes):
            raise DownloadTooLarge(SIZE_LIMIT_MESSAGE)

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
                    downloaded_bytes += len(chunk)
                    if _exceeds_download_limit(downloaded_bytes):
                        raise DownloadTooLarge(SIZE_LIMIT_MESSAGE)
                    f.write(chunk)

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

        # 0-byte kontrolü rename öncesi part dosyası üzerinde yapılır
        if not os.path.exists(part_filepath) or os.path.getsize(part_filepath) == 0:
            raise IOError("İndirilen geçici dosya bulunamadı veya 0 bayt.")

        if os.path.exists(temp_filepath):
            try:
                os.remove(temp_filepath)
            except OSError:
                pass
        os.rename(part_filepath, temp_filepath)

        # Sadece video dosyalarında FFmpeg ses senkronizasyonunu çağır
        if temp_filepath.lower().endswith(('.mp4', '.mkv', '.webm', '.mov', '.avi')):
            fix_media_sync_fast(temp_filepath)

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
        if os.path.exists(part_filepath):
            try:
                os.remove(part_filepath)
            except OSError:
                pass
        if os.path.exists(temp_filepath):
            try:
                os.remove(temp_filepath)
            except OSError:
                pass
        with download_lock:
            download_status[download_id] = {
                'status': 'error',
                'error': SIZE_LIMIT_MESSAGE if isinstance(e, DownloadTooLarge) else 'İndirme sırasında bir hata oluştu.'
            }


def download_gofile(download_id, url, format_type='video', file_format='mp4', quality='best'):
    """Gofile.io dosya veya klasör indirmesi (Tek dosya doğrudan stream, çoklu dosya İki Aşamalı ZIP arşivi)"""
    info = get_gofile_info(url)
    if 'error' in info:
        with download_lock:
            download_status[download_id] = {
                'status': 'error',
                'error': info['error']
            }
        return

    files = info.get('files', [])
    token = info.get('token', '')
    req_headers = {
        'User-Agent': GOFILE_USER_AGENT
    }
    if token:
        wt = get_gofile_wt(token, GOFILE_USER_AGENT, GOFILE_LANGUAGE)
        req_headers['Authorization'] = f"Bearer {token}"
        req_headers['X-Website-Token'] = wt
        req_headers['X-BL'] = GOFILE_LANGUAGE
        req_headers['Cookie'] = f"accountToken={token}"

    # 1. Tek dosya durumu -> Asla ZIP yapılmaz, doğrudan orijinal formatında indirilir!
    if len(files) == 1:
        file_item = files[0]
        direct_link = file_item.get('link')
        if not direct_link:
            with download_lock:
                download_status[download_id] = {
                    'status': 'error',
                    'error': 'Gofile doğrudan indirme bağlantısı bulunamadı.'
                }
            return
        filename = file_item.get('name', 'gofile_file')
        download_direct_stream(download_id, direct_link, filename, filename, headers=req_headers, expected_total=file_item.get('size', 0))
        return

    # 2. Çoklu Dosya / Klasör Durumu -> İki Aşamalı (Staging) Güvenli ZIP Mimarisi
    title = info.get('folder_name') or info.get('title', 'gofile_archive')
    safe_title = re.sub(r'[\\/*?:"<>|]', "", title).strip() or "gofile_archive"
    zip_filename = f"{safe_title}.zip" if not safe_title.lower().endswith('.zip') else safe_title
    
    temp_dir = tempfile.gettempdir()
    temp_filepath = os.path.join(temp_dir, f"{download_id}.zip")
    part_filepath = os.path.join(temp_dir, f"{download_id}.zip.part")
    staging_dir = os.path.join(temp_dir, f"gofile_stage_{download_id}")

    total_all_bytes = sum(f.get('size', 0) for f in files)
    downloaded_all_bytes = 0
    total_files = len(files)
    staged_files = []
    failed_files = []

    # Disk alanı ön kontrolü (DoS ve disk taşması koruması)
    try:
        free_space = shutil.disk_usage(temp_dir).free
        if total_all_bytes > 0 and free_space < (total_all_bytes * 1.5):
            with download_lock:
                download_status[download_id] = {
                    'status': 'error',
                    'error': f'Yetersiz disk alanı. Gerekli: {format_file_size(int(total_all_bytes * 1.5))}, Mevcut: {format_file_size(free_space)}'
                }
            return
    except Exception:
        pass

    start_time = time.time()
    last_update_time = 0
    speed_window = []

    try:
        # Eski geçici part ve staging dizini varsa temizle
        if os.path.exists(part_filepath):
            try:
                os.remove(part_filepath)
            except OSError:
                pass
        if os.path.exists(staging_dir):
            try:
                shutil.rmtree(staging_dir, ignore_errors=True)
            except Exception:
                pass
        os.makedirs(staging_dir, exist_ok=True)

        # =========================================================================
        # 1. AŞAMA: Dosyaları Geçici Alana İndirme ve Doğrulama (Staging)
        # =========================================================================
        for idx, f_info in enumerate(files, 1):
            if download_id in stop_events and stop_events[download_id].is_set():
                logger.info(f"Gofile zip download {download_id} cancelled by user.")
                with download_lock:
                    download_status[download_id] = {
                        'status': 'paused',
                        'percent': round((downloaded_all_bytes / total_all_bytes * 100), 2) if total_all_bytes > 0 else 0,
                        'downloaded': downloaded_all_bytes,
                        'total': total_all_bytes
                    }
                return

            f_name = f_info.get('name') or f"file_{idx}"
            raw_path = f_info.get('path') or f_name
            # Path traversal ve Zip Slip koruması (Windows sürücü harfleri ve ADS temizliği)
            norm_path = os.path.normpath(raw_path).replace('\\', '/')
            clean_parts = []
            for part in norm_path.split('/'):
                if part and part != '..':
                    sanitized_part = re.sub(r'^[a-zA-Z]:|[<>:"|?*]', '', part).strip()
                    if sanitized_part and sanitized_part != '..':
                        clean_parts.append(sanitized_part)
            clean_arcname = '/'.join(clean_parts) or f"file_{idx}"

            f_link = f_info.get('link')
            f_size = f_info.get('size', 0)

            # SSRF ve geçersiz URL kontrolü
            if not f_link or not is_safe_url(f_link):
                failed_files.append((clean_arcname, "Geçersiz veya engellenmiş indirme bağlantısı"))
                continue

            success = False
            last_err = ""
            stage_file_path = os.path.join(staging_dir, f"stg_{idx}.tmp")

            for attempt in range(3):
                if download_id in stop_events and stop_events[download_id].is_set():
                    break

                if os.path.exists(stage_file_path):
                    try:
                        os.remove(stage_file_path)
                    except OSError:
                        pass

                bytes_this_file_before = downloaded_all_bytes
                bytes_downloaded_in_attempt = 0

                try:
                    file_req_headers = dict(req_headers)
                    resp = safe_get(f_link, headers=file_req_headers, stream=True, timeout=25)

                    if resp.status_code == 200:
                        content_type = resp.headers.get('Content-Type', '').lower()
                        if 'text/html' in content_type or 'application/json' in content_type:
                            raise ValueError(f"Geçersiz içerik tipi: {content_type} (CDN hata sayfası döndü)")

                        with open(stage_file_path, 'wb') as sf:
                            for chunk in resp.iter_content(chunk_size=128 * 1024):
                                if download_id in stop_events and stop_events[download_id].is_set():
                                    raise DownloadCancelled("CANCELLED")
                                if chunk:
                                    chunk_len = len(chunk)
                                    if _exceeds_download_limit(downloaded_all_bytes + chunk_len):
                                        raise DownloadTooLarge(SIZE_LIMIT_MESSAGE)
                                    sf.write(chunk)
                                    bytes_downloaded_in_attempt += chunk_len
                                    downloaded_all_bytes += chunk_len

                                    now = time.time()
                                    if now - last_update_time >= 0.25:
                                        last_update_time = now
                                        percent = min((downloaded_all_bytes / total_all_bytes * 90.0), 90.0) if total_all_bytes > 0 else 0
                                        speed_window.append((now, downloaded_all_bytes))
                                        speed_window = [p for p in speed_window if now - p[0] <= 2.0]
                                        if len(speed_window) > 1:
                                            dt = speed_window[-1][0] - speed_window[0][0]
                                            db = speed_window[-1][1] - speed_window[0][1]
                                            speed = db / dt if dt > 0 else 0
                                        else:
                                            speed = downloaded_all_bytes / (now - start_time) if (now - start_time) > 0 else 0

                                        eta = int((total_all_bytes - downloaded_all_bytes) / speed) if speed > 0 and total_all_bytes > downloaded_all_bytes else 0
                                        with download_lock:
                                            download_status[download_id] = {
                                                'status': 'downloading',
                                                'percent': round(percent, 2),
                                                'downloaded': downloaded_all_bytes,
                                                'total': total_all_bytes,
                                                'speed': speed,
                                                'eta': eta,
                                                'file_current': f"Aşama 1/2 ({idx}/{total_files}): {f_name}"
                                            }

                        # İndirme sonrası dosya varlık ve boyut denetimi
                        file_size_on_disk = os.path.getsize(stage_file_path) if os.path.exists(stage_file_path) else 0
                        if file_size_on_disk == 0:
                            raise IOError("İndirilen dosya 0 bayt (boş dosya).")
                        if f_size > 0 and file_size_on_disk < (f_size * 0.95):
                            raise IOError(f"Eksik indirme: Beklenen {f_size} bayt, inen {file_size_on_disk} bayt")

                        staged_files.append((stage_file_path, clean_arcname))
                        success = True
                        break
                    else:
                        last_err = f"HTTP {resp.status_code}"
                        time.sleep(1)
                except (DownloadCancelled, DownloadTooLarge):
                    raise
                except Exception as err:
                    logger.warning(f"Gofile file attempt error ({clean_arcname}): {err}")
                    last_err = type(err).__name__
                    downloaded_all_bytes = bytes_this_file_before
                    if os.path.exists(stage_file_path):
                        try:
                            os.remove(stage_file_path)
                        except OSError:
                            pass
                    time.sleep(1)

            if not success:
                logger.warning(f"Gofile zip: dosya indirilemedi ({clean_arcname}): {last_err}")
                failed_files.append((clean_arcname, last_err))

        # İptal kontrolü
        if download_id in stop_events and stop_events[download_id].is_set():
            with download_lock:
                download_status[download_id] = {
                    'status': 'paused',
                    'percent': round((downloaded_all_bytes / total_all_bytes * 100), 2) if total_all_bytes > 0 else 0,
                    'downloaded': downloaded_all_bytes,
                    'total': total_all_bytes
                }
            return

        # Hiçbir dosya doğrulanamadıysa hata ver
        if not staged_files:
            with download_lock:
                download_status[download_id] = {
                    'status': 'error',
                    'error': 'Klasördeki dosyaların hiçbiri indirilemedi veya doğrulanamadı.'
                }
            return

        # =========================================================================
        # 2. AŞAMA: Sadece Doğrulanmış Sağlam Dosyalarla ZIP Arşivi Paketleme
        # =========================================================================
        with download_lock:
            download_status[download_id] = {
                'status': 'downloading',
                'percent': 95.0,
                'downloaded': downloaded_all_bytes,
                'total': total_all_bytes,
                'speed': 0,
                'eta': 0,
                'file_current': f"Aşama 2/2: ZIP arşivi paketleniyor ({len(staged_files)} dosya)..."
            }

        with zipfile.ZipFile(part_filepath, 'w', compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
            for s_path, arcname in staged_files:
                if os.path.exists(s_path):
                    zf.write(s_path, arcname=arcname)
                    # Diskte çift yer tutulmasını önlemek için yazılan geçici parçayı hemen sil
                    try:
                        os.remove(s_path)
                    except OSError:
                        pass

            if failed_files:
                report_lines = [
                    "MediaHub Gofile İndirici - Bilgilendirme Raporu",
                    "=" * 50,
                    f"Toplam {total_files} dosyadan {len(failed_files)} tanesi sunucu/ağ hatası nedeniyle indirilemedi:",
                    ""
                ]
                for f_p, reason in failed_files:
                    report_lines.append(f"- {f_p} (Hata: {reason})")
                report_lines.append("")
                report_lines.append(f"Kalan {len(staged_files)} dosya başarıyla bu ZIP arşivine eklenmiştir.")
                report_text = "\r\n".join(report_lines)
                zf.writestr("INDIRILEMEYEN_DOSYALAR.txt", report_text.encode('utf-8'))

        # İptal kontrolü
        if download_id in stop_events and stop_events[download_id].is_set():
            with download_lock:
                download_status[download_id] = {
                    'status': 'paused',
                    'percent': round((downloaded_all_bytes / total_all_bytes * 100), 2) if total_all_bytes > 0 else 0,
                    'downloaded': downloaded_all_bytes,
                    'total': total_all_bytes
                }
            return

        # Tamamlandı: part dosyasını hedef dosyaya taşı
        if os.path.exists(temp_filepath):
            try:
                os.remove(temp_filepath)
            except OSError:
                pass
        os.rename(part_filepath, temp_filepath)

        # Oluşan ZIP arşivini kontrol et
        if not os.path.exists(temp_filepath) or os.path.getsize(temp_filepath) == 0:
            raise IOError("Oluşturulan ZIP arşivi diskte bulunamadı veya 0 bayt.")

        with download_lock:
            download_status[download_id] = {
                'status': 'completed',
                'percent': 100,
                'filename': zip_filename,
                'filepath': temp_filepath,
                'title': zip_filename
            }
        logger.info(f"Gofile zip download {download_id} completed: {temp_filepath} ({len(staged_files)}/{total_files} files staged)")

    except DownloadCancelled:
        logger.info(f"Gofile zip download {download_id} cancelled.")
        with download_lock:
            download_status[download_id] = {
                'status': 'paused',
                'percent': round((downloaded_all_bytes / total_all_bytes * 100), 2) if total_all_bytes > 0 else 0,
                'downloaded': downloaded_all_bytes,
                'total': total_all_bytes
            }
    except DownloadTooLarge:
        logger.warning(f"Gofile zip download {download_id} aborted: size limit exceeded")
        with download_lock:
            download_status[download_id] = {
                'status': 'error',
                'error': SIZE_LIMIT_MESSAGE
            }
    except Exception as e:
        logger.exception(f"Gofile zip download error for {download_id}")
        with download_lock:
            download_status[download_id] = {
                'status': 'error',
                'error': 'Arşiv oluşturulurken bir hata oluştu.'
            }
    finally:
        # Hata veya iptal durumunda yarım part dosyasını temizle
        if download_status.get(download_id, {}).get('status') != 'completed':
            if os.path.exists(part_filepath):
                try:
                    os.remove(part_filepath)
                except OSError:
                    pass
        # Staging geçici dizinini her durumda temizle
        if os.path.exists(staging_dir):
            try:
                shutil.rmtree(staging_dir, ignore_errors=True)
            except Exception:
                pass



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


# ==============================================================================
# Space Bunny - Universal Media Stream Resolver (Gelişmiş Çok Katmanlı Ayrıştırıcı)
# ==============================================================================

sniff_cache = {}
SNIFF_CACHE_TTL = 900  # 15 dakika

TRACKER_FILTER_PATTERNS = re.compile(
    r'(doubleclick|googlesyndication|adnxs|adsterra|popads|vast|vpaid|tracker\.mp4|blank\.mp4|adzerk)',
    re.I
)
MEDIA_ENCRYPTION_PATTERNS = re.compile(
    r'(widevine|cenc:pssh|SAMPLE-AES|clearkey)',
    re.I
)
B64_STREAM_PATTERN = re.compile(r'["\'](aHR0c[A-Za-z0-9+/=]{16,})["\']')


def get_from_sniff_cache(url):
    """sniff_cache'ten TTL kontrolü yaparak veri alır."""
    if not url:
        return None
    entry = sniff_cache.get(url)
    if entry:
        if time.time() - entry.get('_cached_at', 0) < SNIFF_CACHE_TTL:
            return entry
        else:
            sniff_cache.pop(url, None)
    return None


def set_to_sniff_cache(url, data):
    """sniff_cache'e veriyi zaman damgasıyla kaydeder."""
    if not url or not data:
        return
    data['_cached_at'] = time.time()
    sniff_cache[url] = data


_cached_ydl_ies = None


def has_native_extractor(url):
    """yt-dlp'nin Generic harici yerel extractor'ı olup olmadığını kontrol eder (0.001 ms)"""
    try:
        global _cached_ydl_ies
        if '_cached_ydl_ies' not in globals() or _cached_ydl_ies is None:
            import yt_dlp
            ydl = yt_dlp.YoutubeDL(build_ydl_opts())
            _cached_ydl_ies = {k: v for k, v in ydl._ies.items() if k != 'Generic'}
        for ie in _cached_ydl_ies.values():
            if ie.suitable(url):
                return True
        return False
    except Exception:
        return False


def decode_embedded_base64_streams(text):
    """JavaScript veya attribute içinde base64 ile kodlanmış stream linklerini çözer."""
    found_urls = []
    if not text:
        return found_urls
    matches = B64_STREAM_PATTERN.findall(text)
    for raw in matches:
        try:
            pad = len(raw) % 4
            padded = raw + ('=' * (4 - pad)) if pad else raw
            decoded = base64.b64decode(padded).decode('utf-8', errors='ignore')
            if any(ext in decoded.lower() for ext in ('.m3u8', '.mp4', '.webm')):
                found_urls.append(decoded)
        except Exception:
            continue
    return found_urls


def clean_obfuscated_escapes(text):
    r"""Hex (\xHH), Unicode (\uHHHH) ve JSON kaçışlarını saf metne çevirir."""
    if not text:
        return text
    text = re.sub(r'\\x([0-9a-fA-F]{2})', lambda m: chr(int(m.group(1), 16)), text)
    text = re.sub(r'\\u([0-9a-fA-F]{4})', lambda m: chr(int(m.group(1), 16)), text)
    text = text.replace(r'\/', '/').replace('&amp;', '&')
    return text


def is_valid_media_stream_url(url_str):
    """URL'nin geçerli bir m3u8 veya mp4/webm video akışı olup olmadığını ve resim/stil olmadığını doğrular."""
    if not url_str or not isinstance(url_str, str):
        return False, None
    lower = url_str.lower()
    if any(lower.endswith(ext) or f'{ext}?' in lower or f'{ext}/' in lower for ext in ['.jpg', '.jpeg', '.png', '.webp', '.gif', '.svg', '.css', '.js', '.vtt', '.srt']):
        return False, None
    if re.search(r'\.m3u8(?:[/?#]|$)', lower):
        return True, 'm3u8'
    if re.search(r'\.(?:mp4|webm)(?:[/?#]|$)', lower):
        return True, 'mp4'
    return False, None


def extract_quality_label(url_str):
    """URL veya etiket içinden çözünürlük bilgisini ayıklar (1080p, 720p vb.)."""
    m = re.search(r'(?:_|\b)(2160|1440|1080|720|480|360|240)p?\b', url_str, re.I)
    if m:
        return f"{m.group(1)}p"
    return None


def unpack_dean_edwards(packed_js):
    """Dean Edwards packer (eval(function(p,a,c,k,e,d)...)) kalıbını saf Python ile çözer."""
    if not packed_js or not isinstance(packed_js, str):
        return packed_js

    pattern = r"}\s*\(\s*(['\"])(.*?)\1\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(['\"])(.*?)\5\.split\(['\"]\|['\"]\)"
    match = re.search(pattern, packed_js, re.DOTALL)
    if not match:
        alt_pattern = r"eval\(function\(p,a,c,k,e,[rd]\).*?\}\((['\"])(.*?)\1\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(['\"])(.*?)\5\.split\(['\"]\|['\"]\)"
        match = re.search(alt_pattern, packed_js, re.DOTALL)

    if not match:
        return packed_js

    try:
        payload = match.group(2)
        radix = int(match.group(3))
        count = int(match.group(4))
        raw_keywords = match.group(6)
        keywords = raw_keywords.split('|')

        chars = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"

        def _base_n(n, b):
            if b <= 0 or b > len(chars):
                return str(n)
            if n == 0:
                return chars[0]
            res = []
            while n > 0:
                res.append(chars[n % b])
                n //= b
            return "".join(reversed(res))

        lookup = {}
        for i in range(count):
            key = _base_n(i, radix)
            val = keywords[i] if i < len(keywords) and keywords[i] else key
            lookup[key] = val

        def _replace_token(m):
            token = m.group(0)
            return lookup.get(token, token)

        unpacked = re.sub(r'\b[0-9a-zA-Z]+\b', _replace_token, payload)
        unpacked = unpacked.replace(r'\"', '"').replace(r"\'", "'").replace(r'\\', '\\')
        return unpacked
    except Exception as e:
        logger.warning(f"Dean Edwards unpack error: {e}")
        return packed_js


def sniff_video_stream(page_url, depth=0, session_cookies=None, referer=None):
    """
    Evrensel Medya Akış Ayrıştırıcısı (Universal Cascaded Media Stream Resolver):
    HTML5, Data Attributes, JSON-LD, Player Konfigürasyonları, Base64 akışları,
    Dinamik Player API sorguları, Dean Edwards JS ve Iframe Cascade üzerinden .m3u8 ve .mp4 akışlarını tespit eder.
    """
    if not is_safe_url(page_url):
        return {'found': False, 'error': 'Güvenlik gereği bu adrese erişilemez (SSRF Koruması).'}

    req_headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36',
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8',
        'Accept-Language': 'tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7',
        'Sec-Ch-Ua': '"Chromium";v="123", "Not:A-Brand";v="8"',
        'Sec-Ch-Ua-Mobile': '?0',
        'Sec-Ch-Ua-Platform': '"Windows"'
    }
    if referer:
        req_headers['Referer'] = referer

    raw_html = ""
    resp_cookies = dict(session_cookies) if session_cookies else {}

    # 1. TLS/WAF Korumasını aşmak için curl_cffi dene, yoksa veya hata verirse standart requests ile devam et
    if HAS_CURL_CFFI:
        try:
            cffi_sess = cffi_requests.Session(impersonate='chrome120')
            if resp_cookies:
                cffi_sess.cookies.update(resp_cookies)
            resp = safe_cffi_get(cffi_sess, page_url, headers=req_headers, timeout=12, stream=True)
            if resp.status_code < 400:
                cffi_chunks = []
                cffi_read = 0
                for chunk in resp.iter_content():
                    cffi_chunks.append(chunk)
                    cffi_read += len(chunk)
                    if cffi_read >= SNIFF_MAX_BYTES:
                        break
                try:
                    resp.close()
                except Exception:
                    pass
                raw_html = b''.join(cffi_chunks)[:SNIFF_MAX_BYTES].decode('utf-8', errors='replace')
                if hasattr(resp, 'cookies') and resp.cookies:
                    resp_cookies.update(dict(resp.cookies))
        except Exception as e:
            logger.debug(f"cffi sniffer fetch fallback: {e}")

    if not raw_html:
        try:
            with requests.Session() as s:
                if resp_cookies:
                    s.cookies.update(resp_cookies)
                with safe_get(page_url, session=s, headers=req_headers, stream=True, timeout=(5, 10)) as resp:
                    if resp.status_code < 400:
                        content_chunks = []
                        total_read = 0
                        for chunk in resp.iter_content(chunk_size=65536):
                            content_chunks.append(chunk)
                            total_read += len(chunk)
                            if total_read >= SNIFF_MAX_BYTES:
                                break
                        raw_html = b''.join(content_chunks).decode('utf-8', errors='replace')
                        if resp.cookies:
                            resp_cookies.update(resp.cookies.get_dict())
        except Exception as e:
            logger.warning(f"Sniffer fetch error for {page_url}: {e}")

    if not raw_html:
        return {'found': False, 'error': 'Sayfa içeriği okunamadı veya erişim engellendi.'}

    # 2. DRM Koruması Tespiti
    if MEDIA_ENCRYPTION_PATTERNS.search(raw_html):
        return {'found': False, 'error': 'Bu video DRM/telif korumalıdır (Widevine/FairPlay).'}

    # 3. Başlık ve Thumbnail Ayıklama
    title = ''
    thumbnail = ''
    og_title_m = re.search(r'<meta[^>]+(?:property|name)=["\']og:title["\'][^>]+content=["\'](.*?)["\']', raw_html, re.I)
    if not og_title_m:
        og_title_m = re.search(r'<meta[^>]+content=["\'](.*?)["\'][^>]+(?:property|name)=["\']og:title["\']', raw_html, re.I)
    if og_title_m:
        title = html.unescape(og_title_m.group(1).strip())
    else:
        t_m = re.search(r'<title[^>]*>(.*?)</title>', raw_html, re.I | re.DOTALL)
        if t_m:
            title = html.unescape(t_m.group(1).strip())

    og_img_m = re.search(r'<meta[^>]+(?:property|name)=["\'](?:og:image|twitter:image)["\'][^>]+content=["\'](.*?)["\']', raw_html, re.I)
    if not og_img_m:
        og_img_m = re.search(r'<meta[^>]+content=["\'](.*?)["\'][^>]+(?:property|name)=["\'](?:og:image|twitter:image)["\']', raw_html, re.I)
    if og_img_m:
        thumbnail = urljoin(page_url, html.unescape(og_img_m.group(1).strip()))

    candidate_streams = []

    def _normalize_and_add(raw_src, quality_label=None):
        if not raw_src or not isinstance(raw_src, str):
            return
        cleaned = clean_obfuscated_escapes(raw_src.strip('\'" \t\r\n'))
        abs_url = urljoin(page_url, cleaned)
        if not is_safe_url(abs_url):
            return
        if TRACKER_FILTER_PATTERNS.search(abs_url):
            return
        valid, stype = is_valid_media_stream_url(abs_url)
        if valid:
            q_val = quality_label or extract_quality_label(abs_url)
            if not any(c['url'] == abs_url for c in candidate_streams):
                candidate_streams.append({
                    'url': abs_url,
                    'type': stype,
                    'quality': q_val
                })

    # a) HTML5 video, source ve genişletilmiş data attribute'ları
    attr_pattern = r'''(?:src|data-src|data-video|data-video-url|data-file|data-stream|data-hls|data-manifest|data-mp4|data-media|data-url|data-source)=["\'](.*?)["\']'''
    for m in re.finditer(attr_pattern, raw_html, re.I):
        _normalize_and_add(m.group(1))

    # b) Meta video etiketleri
    for m in re.finditer(r'<meta[^>]+(?:property|name)=["\'](?:og:video|og:video:url|og:video:secure_url|twitter:player:stream)["\'][^>]+content=["\'](.*?)["\']', raw_html, re.I):
        _normalize_and_add(m.group(1))
    for m in re.finditer(r'<meta[^>]+content=["\'](.*?)["\'][^>]+(?:property|name)=["\'](?:og:video|og:video:url|og:video:secure_url|twitter:player:stream)["\']', raw_html, re.I):
        _normalize_and_add(m.group(1))

    # c) Schema.org LD+JSON
    for script_match in re.finditer(r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', raw_html, re.I | re.DOTALL):
        try:
            ld_data = json.loads(script_match.group(1).strip())
            items = ld_data if isinstance(ld_data, list) else [ld_data]
            for item in items:
                if isinstance(item, dict):
                    if 'VideoObject' in str(item.get('@type')):
                        if item.get('contentUrl'):
                            _normalize_and_add(item['contentUrl'])
                        if item.get('embedUrl'):
                            _normalize_and_add(item['embedUrl'])
        except Exception:
            pass

    # d) Inline JS Konfigürasyonları & JSON Değişkenleri
    js_patterns = [
        r'(?:file|source|src|video_url|stream_url|hls_url)\s*[:=]\s*["\'](https?:[^\s"\'<>]+\.(?:m3u8|mp4|webm)[^\s"\'<>]*)["\']',
        r'(?:file|source|src|video_url|stream_url|hls_url)\s*[:=]\s*["\'](/[^\s"\'<>]+\.(?:m3u8|mp4|webm)[^\s"\'<>]*)["\']',
        r'sources\s*:\s*\[([^\]]+)\]',
        r'["\'](https?:[^\s"\'<>]+\.(?:m3u8|mp4|webm)(?:\?[^\s"\'<>]*)?)["\']',
        r'["\'](/[^\s"\'<>]+\.(?:m3u8|mp4|webm)(?:\?[^\s"\'<>]*)?)["\']'
    ]
    for pattern in js_patterns:
        for m in re.finditer(pattern, raw_html, re.I):
            matched = m.group(1)
            if 'sources' in pattern:
                for sub_m in re.finditer(r'["\'](https?:[^\s"\'<>]+\.(?:m3u8|mp4|webm)[^\s"\'<>]*)["\']', matched, re.I):
                    _normalize_and_add(sub_m.group(1))
                for sub_m in re.finditer(r'["\'](/[^\s"\'<>]+\.(?:m3u8|mp4|webm)[^\s"\'<>]*)["\']', matched, re.I):
                    _normalize_and_add(sub_m.group(1))
            else:
                _normalize_and_add(matched)

    # e) Base64 Kodlanmış Akış Deşifresi
    for b64_url in decode_embedded_base64_streams(raw_html):
        _normalize_and_add(b64_url)

    # f) Dean Edwards JS Unpacker
    for script_match in re.finditer(r'<script\b[^>]*>(.*?)</script>', raw_html, re.I | re.DOTALL):
        script_body = script_match.group(1)
        if 'p,a,c,k,e' in script_body:
            unpacked = unpack_dean_edwards(script_body)
            if unpacked != script_body:
                for m in re.finditer(r'["\'](https?:[^\s"\'<>]+\.(?:m3u8|mp4|webm)[^\s"\'<>]*)["\']', unpacked, re.I):
                    _normalize_and_add(m.group(1))
                for m in re.finditer(r'["\'](/[^\s"\'<>]+\.(?:m3u8|mp4|webm)[^\s"\'<>]*)["\']', unpacked, re.I):
                    _normalize_and_add(m.group(1))
                for b64_url in decode_embedded_base64_streams(unpacked):
                    _normalize_and_add(b64_url)

    # g) Dinamik Player Uç Noktası Taraması (AJAX Source Endpoint Probe)
    ajax_ep_m = re.search(r'(?:baseURL\s*\+\s*)?[\'"]([^\'"]*ajax_sources?\.php[^\'"]*)[\'"]', raw_html, re.I)
    if not ajax_ep_m:
        ajax_ep_m = re.search(r'[\'"]([^\'"]*api/sources?[^\'"]*)[\'"]', raw_html, re.I)
    if ajax_ep_m:
        ajax_path = ajax_ep_m.group(1)
        ajax_target_url = urljoin(page_url, ajax_path)
        vid_m = re.search(r'(?:vid|hash|video_id)\s*[:=]\s*[\'"]([a-zA-Z0-9_-]+)[\'"]', raw_html)
        vid_code = None
        if vid_m:
            vid_code = vid_m.group(1)
        else:
            q_vids = parse_qs(urlparse(page_url).query).get('vid')
            if q_vids:
                vid_code = q_vids[0]

        if vid_code:
            try:
                probe_headers = {
                    'User-Agent': req_headers['User-Agent'],
                    'Referer': page_url,
                    'X-Requested-With': 'XMLHttpRequest',
                    'Origin': f"{urlparse(page_url).scheme}://{urlparse(page_url).netloc}"
                }
                probe_payload = {'vid': vid_code}
                alt_m = re.search(r'(?:get[A-Za-z0-9_]*Player|initPlayer|loadPlayer)\s*\(\s*[^,]+,\s*[\'"]([a-zA-Z0-9_-]+)[\'"]', raw_html)
                if not alt_m:
                    alt_m = re.search(r'[\'"]alternative[\'"]\s*:\s*[\'"]([a-zA-Z0-9_-]+)[\'"]', raw_html)
                if alt_m:
                    probe_payload['alternative'] = alt_m.group(1)
                    probe_payload['ord'] = '0'

                if not is_safe_url(ajax_target_url):
                    raise UnsafeURLError('Güvenli olmayan AJAX uç noktası engellendi')
                with requests.Session() as api_sess:
                    if resp_cookies:
                        api_sess.cookies.update(resp_cookies)
                    api_resp = safe_request('POST', ajax_target_url, session=api_sess, data=probe_payload, headers=probe_headers, timeout=12)
                if api_resp.status_code != 200 and HAS_CURL_CFFI:
                    api_cffi = cffi_requests.Session(impersonate='chrome120')
                    if resp_cookies:
                        api_cffi.cookies.update(resp_cookies)
                    api_resp = safe_cffi_post(api_cffi, ajax_target_url, data=probe_payload, headers=probe_headers, timeout=12)

                if api_resp.status_code == 200 and api_resp.text:
                    try:
                        api_data = api_resp.json()
                        sources = api_data.get('source') or []
                        if isinstance(sources, list):
                            for s_item in sources:
                                if isinstance(s_item, dict):
                                    f_url = s_item.get('file') or s_item.get('src')
                                    lbl = s_item.get('label')
                                    if f_url:
                                        _normalize_and_add(f_url, quality_label=lbl)
                        elif isinstance(sources, str):
                            _normalize_and_add(sources)
                    except Exception:
                        pass
            except Exception as e:
                logger.debug(f"Dynamic player endpoint probe exception: {e}")

    # Aday akışlardan en kalitelisini seç (m3u8 öncelikli, mp4 ise yüksek çözünürlük)
    if candidate_streams:
        m3u8_streams = [c for c in candidate_streams if c['type'] == 'm3u8']
        if m3u8_streams:
            chosen = m3u8_streams[0]
        else:
            quality_rank = {'2160p': 6, '1440p': 5, '1080p': 4, '720p': 3, '480p': 2, '360p': 1, '240p': 0}
            candidate_streams.sort(key=lambda x: quality_rank.get(x.get('quality'), -1), reverse=True)
            chosen = candidate_streams[0]

        avail_qualities = [c.get('quality') for c in candidate_streams if c.get('quality')]
        return {
            'found': True,
            'title': title or 'Web Video Akışı',
            'thumbnail': thumbnail,
            'direct_link': chosen['url'],
            'stream_type': chosen['type'],
            'quality': chosen.get('quality') or 'best',
            'available_qualities': avail_qualities,
            'referer': page_url,
            'headers': {
                'User-Agent': req_headers['User-Agent'],
                'Referer': page_url,
                'Origin': f"{urlparse(page_url).scheme}://{urlparse(page_url).netloc}"
            }
        }

    # 4. İkincil Aşama: İframe İncelemesi (depth == 0 ise)
    if depth == 0:
        iframe_srcs = re.findall(r'<iframe\b[^>]*src=["\'](.*?)["\']', raw_html, re.I)
        valid_iframes = []
        for src in iframe_srcs:
            src = src.strip()
            if not src or src.startswith(('javascript:', 'about:', '#')):
                continue
            abs_iframe = urljoin(page_url, src)
            if not is_safe_url(abs_iframe):
                continue
            if TRACKER_FILTER_PATTERNS.search(abs_iframe):
                continue
            lower_iframe = abs_iframe.lower()
            if any(ign in lower_iframe for ign in ['google.', 'doubleclick.', 'facebook.com', 'twitter.com', 'disqus.com', 'recaptcha']):
                continue
            if abs_iframe not in valid_iframes:
                valid_iframes.append(abs_iframe)

        # Video oynatıcı içeren iframe'leri öne al
        valid_iframes.sort(key=lambda u: 0 if any(k in u.lower() for k in ['embed', 'player', '/v/', 'play', 'video']) else 1)

        for iframe_url in valid_iframes[:3]:
            logger.info(f"Sniffer cascading to iframe (depth=1): {iframe_url}")
            sub_res = sniff_video_stream(iframe_url, depth=1, session_cookies=resp_cookies, referer=page_url)
            if sub_res.get('found'):
                return {
                    'found': True,
                    'title': title or sub_res.get('title') or 'Web Video Akışı',
                    'thumbnail': thumbnail or sub_res.get('thumbnail') or '',
                    'direct_link': sub_res['direct_link'],
                    'stream_type': sub_res['stream_type'],
                    'quality': sub_res.get('quality') or 'best',
                    'available_qualities': sub_res.get('available_qualities', []),
                    'referer': iframe_url,
                    'headers': sub_res.get('headers') or {
                        'User-Agent': req_headers['User-Agent'],
                        'Referer': iframe_url,
                        'Origin': f"{urlparse(iframe_url).scheme}://{urlparse(iframe_url).netloc}"
                    }
                }
            elif sub_res.get('error') and 'DRM' in sub_res.get('error', ''):
                return sub_res

    return {'found': False, 'error': 'Video akışı tespit edilemedi.'}


def get_video_info(url, lang='tr', mode=None):
    """Video bilgilerini alır, maksimum kaliteyi ve YouTube video/playlist ikilemini tespit eder"""
    if not url:
        return {'error': 'URL gerekli'}

    clean_url = clean_video_url(url, mode=mode)
    lower_url = clean_url.lower()

    if 'gofile.io' in lower_url:
        return get_gofile_info(clean_url)

    if is_sxyprn_host(clean_url):
        return get_custom_stream_info(clean_url)

    # Kademeli Video Sniffer: Yerel yt-dlp extractor'ı olmayan siteleri tara
    if not has_native_extractor(clean_url):
        logger.info(f"Checking video sniffer for non-native URL: {clean_url}")
        sniff_res = sniff_video_stream(clean_url)
        if sniff_res.get('found'):
            set_to_sniff_cache(clean_url, sniff_res)
            return {
                'title': sniff_res.get('title') or 'Web Video Akışı',
                'thumbnail': sniff_res.get('thumbnail') or '',
                'duration': 0,
                'uploader': 'Web Akışı',
                'direct_link': sniff_res['direct_link'],
                'stream_type': sniff_res['stream_type'],
                'is_sniffed': True,
                'max_quality': sniff_res.get('quality') or 'best',
                'available_qualities': sniff_res.get('available_qualities', []),
                'extension': 'mp4',
                'ext': 'mp4'
            }
        elif sniff_res.get('error') and 'DRM' in sniff_res.get('error', ''):
            return {'error': sniff_res['error']}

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
    ydl_opts = build_ydl_opts(ydl_opts)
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
        if not is_youtube_url(clean_url):
            logger.info(f"yt-dlp extract failed ({e}), falling back to universal sniffer: {clean_url}")
            sniff_res = sniff_video_stream(clean_url)
            if sniff_res.get('found'):
                set_to_sniff_cache(clean_url, sniff_res)
                return {
                    'title': sniff_res.get('title') or 'Web Video Akışı',
                    'thumbnail': sniff_res.get('thumbnail') or '',
                    'duration': 0,
                    'uploader': 'Web Akışı',
                    'direct_link': sniff_res['direct_link'],
                    'stream_type': sniff_res['stream_type'],
                    'is_sniffed': True,
                    'max_quality': sniff_res.get('quality') or 'best',
                    'available_qualities': sniff_res.get('available_qualities', []),
                    'extension': 'mp4',
                    'ext': 'mp4'
                }
        logger.exception("get_video_info error")
        return {'error': 'Video bilgisi alınırken bir hata oluştu.'}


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

    ydl_opts = build_ydl_opts(ydl_opts)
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
        logger.exception("get_playlist_info error")
        return {'error': 'Playlist bilgisi alınırken bir hata oluştu.'}


def download_video_with_progress(download_id, url, format_type='video', file_format='mp4', quality='best', mode=None):
    """Video veya ses indirir, kalite ve alan tasarrufu seçeneklerini uygular, progress takibi yapar"""
    # YouTube için mode='video' veya tekil indirme durumunda sadece video linkini kullan
    clean_target_url = clean_video_url(url, mode=mode or 'video') if is_youtube_url(url) else clean_video_url(url)
    lower_url = clean_target_url.lower()

    # Gofile.io ve Özel Akış Sağlayıcısı için doğrudan akış indiricisini çalıştır
    if 'gofile.io' in lower_url:
        return download_gofile(download_id, clean_target_url, format_type, file_format, quality)

    if is_sxyprn_host(clean_target_url):
        return download_custom_stream(download_id, clean_target_url, format_type, file_format, quality)

    # Sniffer ve Doğrudan Akış Kontrolü
    sniff_info = get_from_sniff_cache(clean_target_url) or sniff_cache.get(clean_target_url)
    is_direct_stream_url = any(clean_target_url.split('?')[0].lower().endswith(ext) for ext in ['.mp4', '.m3u8', '.webm'])

    if not sniff_info and (is_direct_stream_url or not has_native_extractor(clean_target_url)):
        if is_direct_stream_url:
            stype = 'm3u8' if '.m3u8' in clean_target_url.lower() else 'mp4'
            sniff_info = {
                'found': True,
                'title': 'video',
                'direct_link': clean_target_url,
                'stream_type': stype,
                'headers': {
                    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
                }
            }
        else:
            res = sniff_video_stream(clean_target_url)
            if res.get('found'):
                sniff_info = res
                set_to_sniff_cache(clean_target_url, res)

    if sniff_info and sniff_info.get('found'):
        stream_type = sniff_info.get('stream_type')
        direct_link = sniff_info.get('direct_link')
        title = sniff_info.get('title') or 'video'
        sniff_headers = sniff_info.get('headers') or {}

        if stream_type == 'mp4':
            filename = f"{download_id}.mp4"
            logger.info(f"Direct stream download initiated via sniffer for {download_id}: {direct_link}")
            return download_direct_stream(download_id, direct_link, filename, title, headers=sniff_headers)
        elif stream_type == 'm3u8':
            logger.info(f"M3U8 HLS stream forwarded to yt-dlp via sniffer for {download_id}: {direct_link}")
            clean_target_url = direct_link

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
                if _exceeds_download_limit(downloaded):
                    raise DownloadTooLarge(SIZE_LIMIT_MESSAGE)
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
        except (DownloadCancelled, DownloadTooLarge):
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
                # Çoklu Platform Format Seçimi ve AV-Sync Koruma Kalkanı:
                ydl_opts = {
                    'format': 'bestvideo+bestaudio/best[ext=mp4]/best',
                    'outtmpl': temp_file.replace('.tmp', '.%(ext)s'),
                    'merge_output_format': video_format,
                    'hls_prefer_native': False,
                    'downloader_args': AV_SYNC_DOWNLOADER_ARGS,
                    'postprocessor_args': AV_SYNC_POSTPROCESSOR_ARGS,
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
                # MP4: Opus ses Windows oynatıcılarında desteklenmez, AAC'ye dönüştür, zaman damgalarını hizala
                if video_format == 'mp4':
                    ydl_opts['postprocessor_args'] = {
                        'Merger': [
                            '-c:v', 'copy',
                            '-c:a', 'aac',
                            '-b:a', audio_bitrate,
                            '-af', 'aresample=async=1000:min_hard_comp=0.100000:first_pts=0',
                            '-avoid_negative_ts', 'make_zero',
                            '-fflags', '+genpts+discardcorrupt'
                        ],
                    }

        if sniff_info and sniff_info.get('headers'):
            ydl_opts['http_headers'] = sniff_info['headers']

        ydl_opts = build_ydl_opts(ydl_opts, download=True)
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
            
            if not os.path.exists(filename):
                # max_filesize aşıldığında yt-dlp sessizce atlar: boyut ipucu limiti aşıyorsa net hata ver
                size_hint = info.get('filesize') or info.get('filesize_approx') or 0
                if not size_hint:
                    size_hint = sum((f.get('filesize') or f.get('filesize_approx') or 0) for f in (info.get('requested_formats') or []))
                if _exceeds_download_limit(size_hint):
                    raise DownloadTooLarge(SIZE_LIMIT_MESSAGE)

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
        if (isinstance(e, DownloadTooLarge) or isinstance(getattr(e, 'exc_info', (None, None))[1], DownloadTooLarge)
                or 'max-filesize' in str(e).lower() or 'larger than' in str(e).lower()):
            logger.warning(f"Download {download_id} aborted: size limit exceeded")
            _cleanup_partial_downloads(download_id)
            with download_lock:
                download_status[download_id] = {
                    'status': 'error',
                    'error': SIZE_LIMIT_MESSAGE
                }
            return
        logger.exception(f"Download error for {download_id}")
        if not is_yt and not (sniff_info and sniff_info.get('found')):
            try:
                fb_res = sniff_video_stream(clean_target_url)
                if fb_res.get('found') and fb_res.get('direct_link'):
                    stype = fb_res.get('stream_type')
                    d_link = fb_res.get('direct_link')
                    d_title = fb_res.get('title') or 'video'
                    d_headers = fb_res.get('headers') or {}
                    if stype == 'mp4':
                        filename = f"{download_id}.mp4"
                        return download_direct_stream(download_id, d_link, filename, d_title, headers=d_headers)
            except Exception as fb_err:
                logger.warning(f"Download sniffer fallback failed: {fb_err}")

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
            ydl_opts = build_ydl_opts(ydl_opts)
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
    url_ok, url_err = validate_input_url(url)
    if not url_ok:
        return jsonify({'error': url_err}), 400

    yt_details = parse_youtube_url_details(url)
    if mode == 'playlist' and yt_details.get('playlist_id'):
        info = get_playlist_info(url, lang=lang, mode='playlist')
    else:
        info = get_video_info(url, lang=lang, mode=mode or ('video' if yt_details.get('has_both') else None))

    if isinstance(info, dict):
        info.setdefault('has_both', yt_details['has_both'])
        info.setdefault('video_id', yt_details['video_id'])
        info.setdefault('playlist_id', yt_details['playlist_id'])
        # Token güvenliği: Sunucu token'ı asla JSON yanıtıyla istemciye sızdırılmamalıdır
        info.pop('token', None)
    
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
    url_ok, url_err = validate_input_url(url)
    if not url_ok:
        return jsonify({'error': url_err}), 400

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
    url_ok, url_err = validate_input_url(url)
    if not url_ok:
        return jsonify({'error': url_err}), 400

    # Eşzamanlı indirme sınırı
    if not download_slots.acquire(blocking=False):
        return jsonify({'error': 'Çok fazla eşzamanlı indirme var, lütfen daha sonra tekrar deneyin'}), 429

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
        target=_download_worker,
        args=(download_id, url, format_type, file_format, quality, mode),
        daemon=True
    )
    try:
        thread.start()
    except Exception:
        download_slots.release()
        raise
    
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

        if not download_slots.acquire(blocking=False):
            return jsonify({'error': 'Çok fazla eşzamanlı indirme var, lütfen daha sonra tekrar deneyin'}), 429

        # Durumu güncelle
        download_status[download_id] = {
            'status': 'queued',
            'percent': status.get('percent', 0)
        }
        stop_events[download_id] = threading.Event()
        
    # Yeni thread başlat
    thread = threading.Thread(
        target=_download_worker,
        args=(download_id, task['url'], task['format_type'], task['file_format'], task['quality'], task.get('mode')),
        daemon=True
    )
    try:
        thread.start()
    except Exception:
        download_slots.release()
        raise
    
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
    host = get_bind_host()
    if debug and is_unspecified_host(host):
        raise SystemExit('FLASK_DEBUG açıkken tüm arayüzlere (0.0.0.0 / ::) bağlanmak reddedildi (Werkzeug debugger uzaktan kod çalıştırır). HOST=127.0.0.1 kullanın.')
    app.run(host=host, port=port, debug=debug)