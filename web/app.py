from flask import Flask, render_template, request, jsonify, send_file, Response, stream_with_context
from flask_cors import CORS
import yt_dlp
import os
import re
import requests
from pathlib import Path
import tempfile
import json
import threading
import uuid
import time
from urllib.parse import urlparse, parse_qs, quote  # quote eklendi
from collections import defaultdict

app = Flask(__name__)
CORS(app)

# İndirme durumları ve kuyruğu
download_queue = {}
download_status = {}
download_tasks = {}  # İndirme parametrelerini saklar
stop_events = {}     # İndirmeyi durdurmak için sinyaller
download_lock = threading.Lock()

# YouTube Data API v3 için (opsiyonel - arama için)
YOUTUBE_API_KEY = os.getenv('YOUTUBE_API_KEY', '')


def clean_youtube_url(url):
    """YouTube URL'sini temizler - & işaretinden sonrasını ve playlist parametrelerini kaldırır"""
    if not url:
        return url
    
    # URL'yi parse et
    parsed = urlparse(url)
    
    # Video ID'yi al
    if 'youtube.com/watch' in url or 'youtu.be' in url:
        # Video ID'yi çıkar
        video_id = None
        if 'youtu.be' in url:
            # youtu.be/VIDEO_ID formatı
            video_id = parsed.path.lstrip('/').split('?')[0].split('&')[0]
        elif 'watch' in parsed.path or 'v=' in parsed.query:
            # youtube.com/watch?v=VIDEO_ID formatı
            query_params = parse_qs(parsed.query)
            if 'v' in query_params:
                video_id = query_params['v'][0].split('&')[0]
        
        if video_id:
            # Temiz URL oluştur
            return f"https://www.youtube.com/watch?v={video_id}"
    
    # Eğer playlist URL'si ise, sadece video ID'yi al
    if 'list=' in url:
        # Playlist URL'sinden video ID'yi çıkar
        match = re.search(r'[?&]v=([^&]+)', url)
        if match:
            video_id = match.group(1)
            return f"https://www.youtube.com/watch?v={video_id}"
    
    # Diğer durumlar için orijinal URL'yi döndür
    return url.split('&')[0] if '&' in url else url


def extract_video_id(url):
    """YouTube URL'den video ID çıkarır"""
    url = clean_youtube_url(url)
    patterns = [
        r'(?:youtube\.com\/watch\?v=|youtu\.be\/|youtube\.com\/embed\/)([^&\n?#]+)',
        r'youtube\.com\/watch\?.*v=([^&\n?#]+)'
    ]
    for pattern in patterns:
        match = re.search(pattern, url)
        if match:
            return match.group(1)
    return None


def get_video_info(url, lang='tr'):
    """Video bilgilerini alır ve maksimum kaliteyi tespit eder"""
    url = clean_youtube_url(url)
    ydl_opts = {
        'quiet': True,
        'no_warnings': True,
        'headers': {
            'Accept-Language': 'tr-TR,tr;q=0.9' if lang == 'tr' else 'en-US,en;q=0.9'
        }
    }
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            
            # Playlist kontrolü
            if 'entries' in info and info.get('_type') == 'playlist':
                # Playlist ise ilk videoyu al
                entries = [e for e in info.get('entries', []) if e]
                if entries:
                    info = entries[0]
                else:
                    return {'error': 'Playlist boş veya erişilemiyor'}
            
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
            
            # Eğer hiç kalite bulunamazsa varsayılan olarak 'best'
            if max_height == 0:
                max_quality = 'best'
            
            return {
                'title': info.get('title', 'Bilinmeyen'),
                'thumbnail': info.get('thumbnail', ''),
                'duration': info.get('duration', 0),
                'uploader': info.get('uploader', ''),
                'view_count': info.get('view_count', 0),
                'max_quality': max_quality,
                'max_height': max_height,
                'available_qualities': sorted(list(available_qualities), reverse=True) if available_qualities else []
            }
    except Exception as e:
        return {'error': str(e)}


def get_playlist_info(url, lang='tr'):
    """Playlist bilgilerini ve içindeki videoları döndürür"""
    # Playlist özelinde URL'yi fazla temizlemeden kullanmak daha güvenli
    if not url:
        return {'error': 'Playlist URL gerekli'}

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
            info = ydl.extract_info(url, download=False)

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
                # En son genelde en yüksek kalite olur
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

        # Playlist genel resmi: liste thumbnail'i ya da ilk videonun thumbnail'i
        playlist_thumb = info.get('thumbnail')
        if not playlist_thumb and entries:
            playlist_thumb = entries[0]['thumbnail']

        return {
            'title': info.get('title', 'Playlist'),
            'uploader': info.get('uploader') or info.get('channel', ''),
            'thumbnail': playlist_thumb,
            'video_count': len(entries),
            'entries': entries,
        }
    except Exception as e:
        return {'error': str(e)}


def download_video_with_progress(download_id, url, format_type='video', file_format='mp4', quality='best'):
    """Video veya ses indirir ve progress takibi yapar"""
    url = clean_youtube_url(url)
    
    # Geçici dosya oluştur
    temp_dir = tempfile.gettempdir()
    temp_file = os.path.join(temp_dir, f"{download_id}.tmp")
    
    def progress_hook(d):
        try:
            status = d.get('status')
            if status == 'downloading':
                # Durdurma sinyalini kontrol et
                if download_id in stop_events and stop_events[download_id].is_set():
                    raise Exception("DOWNLOAD_ABORTED")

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
                print(f"Progress update for {download_id}: {percent:.2f}%")
                
            elif status == 'finished':
                with download_lock:
                    download_status[download_id] = {
                        'status': 'processing',
                        'percent': 95
                    }
                print(f"Download finished for {download_id}, processing...")
        except Exception as e:
            # Progress hook hatası indirmeyi durdurmamalı
            print(f"Progress hook error for {download_id}: {e}")
    
    try:
        if format_type == 'audio':
            # Ses formatı ve kalite ayarları
            audio_codec = file_format.lower()
            quality_map = {
                '128': '128',
                '192': '192',
                '256': '256',
                '320': '320',
                'best': '192'
            }
            audio_quality = quality_map.get(quality, '192')
            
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
            
            # Kalite format string'leri - yt-dlp format seçimi
            if quality == 'best':
                format_string = 'bestvideo+bestaudio[ext=m4a]/bestvideo+bestaudio/best'
            else:
                # Kalite değerini sayıya çevir (örn: '1080p' -> 1080)
                height = int(quality.replace('p', ''))
                # ext=mp4 filtresi kullanılmaz: YouTube 1080p+ akışları genelde webm/vp9
                # olur; mp4 filtresi yalnızca 360p gibi düşük progressive formatları seçer.
                format_string = (
                    f'bestvideo[height={height}]+bestaudio[ext=m4a]/'
                    f'bestvideo[height={height}]+bestaudio/'
                    f'bestvideo[height<={height}]+bestaudio[ext=m4a]/'
                    f'bestvideo[height<={height}]+bestaudio/'
                    f'best[height<={height}]/best'
                )
            
            ydl_opts = {
                'format': format_string,
                'outtmpl': temp_file.replace('.tmp', '.%(ext)s'),
                'merge_output_format': video_format,
                'progress_hooks': [progress_hook],
                'noprogress': False,
                'quiet': True,
                'no_warnings': True,
            }
            # MP4: Opus ses Windows oynatıcılarında desteklenmez, AAC'ye dönüştür
            if video_format == 'mp4':
                ydl_opts['postprocessor_args'] = {
                    'Merger': ['-c:v', 'copy', '-c:a', 'aac', '-b:a', '192k'],
                }
        
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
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
    except Exception as e:
        error_msg = str(e)
        status_val = 'error'
        
        if error_msg == "DOWNLOAD_ABORTED":
            status_val = 'paused'
            error_msg = None
            print(f"Download {download_id} paused by user.")
        
        with download_lock:
            download_status[download_id] = {
                'status': status_val,
                'error': error_msg
            }
            if status_val == 'error':
                print(f"Download error for {download_id}: {error_msg}")


def search_youtube(query, max_results=10):
    """YouTube'da arama yapar"""
    if not YOUTUBE_API_KEY:
        # API key yoksa yt-dlp ile arama yap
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
            return {'error': str(e)}
    else:
        # YouTube Data API v3 kullan
        try:
            search_url = 'https://www.googleapis.com/youtube/v3/search'
            params = {
                'part': 'snippet',
                'q': query,
                'type': 'video',
                'maxResults': max_results,
                'key': YOUTUBE_API_KEY
            }
            response = requests.get(search_url, params=params)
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
            return {'error': str(e)}


@app.route('/')
def index():
    return render_template('index.html')


@app.route('/api/info', methods=['POST'])
def get_info():
    """Video bilgilerini döndürür"""
    data = request.json
    url = data.get('url', '')
    lang = data.get('lang', 'tr')
    
    if not url:
        return jsonify({'error': 'URL gerekli'}), 400
    
    info = get_video_info(url, lang)
    return jsonify(info)


@app.route('/api/playlist/info', methods=['POST'])
def get_playlist():
    """Playlist bilgilerini döndürür"""
    data = request.json
    url = data.get('url', '')
    lang = data.get('lang', 'tr')

    if not url:
        return jsonify({'error': 'Playlist URL gerekli'}), 400

    info = get_playlist_info(url, lang)
    return jsonify(info)


@app.route('/api/download', methods=['POST'])
def download():
    """Video veya ses indirmeyi kuyruğa ekler"""
    data = request.json
    url = data.get('url', '')
    format_type = data.get('format', 'video')
    file_format = data.get('file_format', 'mp4')
    quality = data.get('quality', 'best')
    
    if not url:
        return jsonify({'error': 'URL gerekli'}), 400
    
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
            'quality': quality
        }
        stop_events[download_id] = threading.Event()
    
    # Arka planda indirmeyi başlat
    thread = threading.Thread(
        target=download_video_with_progress,
        args=(download_id, url, format_type, file_format, quality),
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
        if status.get('status') == 'downloading':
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
        args=(download_id, task['url'], task['format_type'], task['file_format'], task['quality']),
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
    """İndirilen dosyayı stream eder ve orijinal ismiyle tarayıcıya gönderir"""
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
    final_filename = f"{safe_title}{file_ext}"

    # 4. HTTP Başlığı için ismin güvenli hale getirilmesi (URL Encoding)
    # Bu kısım 'UnicodeEncodeError: latin-1' hatasını çözer.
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
            
            # Dosyayı stream tamamlandıktan sonra sil
            def delete_file_after_delay():
                import time
                time.sleep(2)
                try:
                    if os.path.exists(filepath):
                        os.remove(filepath)
                    with download_lock:
                        if download_id in download_status:
                            del download_status[download_id]
                except Exception as e:
                    print(f"Error deleting file: {e}")
            
            threading.Thread(target=delete_file_after_delay, daemon=True).start()
    
    # Header formatı RFC 6266 standartlarına göre düzenlendi
    # filename*=UTF-8''... yapısı tüm modern tarayıcılar (Chrome, Edge, Firefox) tarafından desteklenir
    # ve Türkçe karakterleri doğru gösterir.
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