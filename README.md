# 🎬 Evrensel Video ve Dosya İndirici (Universal Downloader)

YouTube, TikTok, Twitter / X, Instagram, Bulut Depolama (Gofile vb.), Web Akışları, Facebook, Reddit ve Vimeo gibi tüm popüler platformlardan yüksek kaliteli video ve ses indirmek için modern, güvenli, hafif ve tam donanımlı web uygulaması.

---

## 📁 Proje Yapısı

```text
youtubeDownloader/
├── app.py                      # Flask backend API & SSRF korumalı indirme motoru
├── templates/
│   ├── index.html              # YouTube & Evrensel İndirici sekmeli modern arayüz (SPA)
│   └── general.html            # Bağımsız Evrensel İndirici sayfası (/genel)
├── tests/
│   └── test_ssrf.py            # SSRF, yönlendirme, boyut sınırı ve indirme slotu testleri
├── requirements.txt            # Python bağımlılıkları (Flask, yt-dlp, gunicorn vb.)
├── Dockerfile                  # Docker konteyner tanımı (1 worker, güvenli yapı)
├── docker-compose.yml          # Tek komutla Docker dağıtımı
├── .dockerignore               # Docker derleme hariç tutma listesi
├── .gitignore                  # Python, ortam ve geçici dosya filtreleri
└── README.md                   # Ana dokümantasyon
```

---

## ✨ Temel Özellikler

### 🌐 1. Evrensel Video ve Dosya İndirici (`/` ve `/genel`)
* **Geniş ve Saygın Platform Desteği:**
  * 🔴 **YouTube**
  * 🎵 **TikTok**
  * 𝕏 **Twitter / X**
  * 📸 **Instagram**
  * 📦 **Bulut Depolama (Gofile vb.)** (ZIP, arşiv ve direkt dosya indirme)
  * 🌐 **Web Akışları** (HTML5 video, genel MP4/HLS akışları)
  * 📘 **Facebook**
  * 🤖 **Reddit**
  * 🎥 **Vimeo**
* **⚡ Kalite / Boyut Seçici (Yer Tasarrufu Modu):**
  * **Video Seçenekleri:**
    * `[ 🏆 En Yüksek Kalite (1080p+) ]` - Maksimum görsel deneyim
    * `[ ⚖️ Standart / Dengeli (720p) ]` - Hızlı ve dengeli
    * `[ 💾 Yer Tasarrufu (480p / 360p) ]` - Minimum disk ve kota kullanımı
  * **Ses Seçenekleri:**
    * `[ 🎵 Yüksek Kalite (320 kbps) ]` - Kristal stüdyo netliği
    * `[ ⚖️ Standart (192 kbps) ]` - Günlük dengeli dinleme
    * `[ 💾 Yer Tasarrufu (128 kbps) ]` - Ultra hafif dosya boyutu
* **Akıllı Platform Tespiti:** Yapıştırılan bağlantıyı otomatik algılayan renkli rozetler ve dosya türüne göre optimize edilen indirme seçenekleri.

---

### 🔴 2. Gelişmiş YouTube Modu
* **🔀 Akıllı Video vs. Oynatma Listesi (Playlist) Seçici:**
  * Hem tekil video (`v=`) hem de oynatma listesi (`list=`) içeren karma bağlantılarda URL'yi zorla budamaz veya kullanıcıyı tek bir yola kısıtlamaz.
  * Kullanıcıya modern bir seçim modalı sunar:
    * `[ 🎬 Yalnızca Bu Videoyu İndir ]`
    * `[ 📂 Tüm Oynatma Listesini İndir (Playlist) ]`
* **Hassas Kalite Seçimi:** 4K UHD (2160p), 2K QHD (1440p), 1080p, 720p, 480p, 360p ve en iyi ses ayrıştırma.
* **Oynatma Listesi (Playlist) Yönetimi:** Tüm listeyi analiz etme, video arama/filtreleme, toplu veya seçmeli indirme.
* **Entegre Video Arama:** YouTube Data API veya yt-dlp destekli yerleşik video arama ve tek tıkla getirme.
* **Ses Dönüştürme:** Yüksek kaliteli MP3 ve WAV formatları.

---

### 🛡️ Güvenlik & Performans Mimarisi
* **SSRF Koruması:** `127.0.0.1`, `localhost`, AWS/Cloud metadata (`169.254.x`) ve yerel ağ (LAN) adresleri engellidir. Yalnızca kamuya açık web URL'leri işlenir.
* **Gerçek Duraklatma (Pause/Resume):** yt-dlp `DownloadCancelled` mekanizması ile indirmeler anında duraklatılır ve çift indirme yarış durumları (race condition) engellenir.
* **İndirme Boyut Sınırı:** Varsayılan 4 GB; `MAX_DOWNLOAD_MB` env ile değiştirilir (`0` = sınırsız, diski doldurma riskine dikkat). Biten dosyalar temp klasöründe "Temizle" ile silinene kadar kalır.
* **API Sızıntı Koruması:** Arama ve indirme hatalarında sunucu yolları istemciye asla sızdırılmaz.
* **Docker Tekil Durum:** Gunicorn tek worker mimarisiyle sıfır 404/durum kaybı.

---

## 🚀 Kurulum ve Çalıştırma

### Gereksinimler
* **Python 3.10+**
* **FFmpeg** (Ses dönüştürme ve video birleştirme için)

### Yerel Çalıştırma

1. Bağımlılıkları yükleyin:
   ```bash
   pip install -r requirements.txt
   ```

2. Sunucuyu başlatın:
   ```bash
   python app.py
   ```

3. Tarayıcınızda açın:
   * YouTube & Sekmeli Arayüz: `http://localhost:5000/`
   * Bağımsız Evrensel İndirici: `http://localhost:5000/genel`

---

### Docker ile Çalıştırma

```bash
docker compose up -d --build
```
Uygulama `http://localhost:5000` portunda yayına girecektir.

---

### Ortam Değişkenleri

Hepsi isteğe bağlıdır; boş bırakılırsa varsayılan kullanılır.

| Değişken | Varsayılan | Açıklama |
| --- | --- | --- |
| `HOST` | `0.0.0.0` | Sunucunun bağlanacağı adres |
| `PORT` | `5000` | Sunucu portu (yerel CORS kuralı da bu portu kullanır) |
| `FLASK_DEBUG` | `false` | `true` ile Flask debug modu (yalnız `python app.py`; güvenlik için `HOST=127.0.0.1` ister) |
| `MAX_DOWNLOAD_MB` | `4096` | İndirme boyut sınırı (MB); `0` = sınırsız |
| `ALLOW_PUBLIC_CLIENTS` | boş | `1` ise yerel/özel ağ dışındaki istemcilere de izin verilir |
| `ALLOWED_HOSTS` | boş | Ek izinli `Host` adları (virgülle) |
| `CORS_ORIGINS` | boş | Ek izinli CORS origin'leri (virgülle, `*` yok sayılır) |
| `YOUTUBE_API_KEY` | boş | YouTube Data API ile arama; yoksa yt-dlp kullanılır |
| `GOFILE_API_TOKEN` | boş | Gofile hesap token'ı; yoksa misafir hesap açılır |
| `GOFILE_WT_SALT` | yerleşik değer | Gofile website token hesabındaki tuz |

---

### Testleri Çalıştırma

Bağımlılıklar yüklendikten sonra proje kökünde:

```bash
python -m unittest discover -s tests
```

