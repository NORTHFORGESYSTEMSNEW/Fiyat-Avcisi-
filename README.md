# Fiyat Avcısı

Modern Flask + Tailwind CSS arayüzüyle ürün fiyatlarını farklı kaynaklardan toplayan, en ucuz, en pahalı ve ortalama fiyatı analiz eden fiyat karşılaştırma uygulaması.

NorthForge Systems tarafından geliştirildi.

## Özellikler

- Ürün adına göre canlı fiyat arama
- Google Custom Search API entegrasyonu
- Google Shopping HTML fallback denemesi
- n11, Vatan Bilgisayar ve Epey kaynak parser desteği
- Regex ile TL fiyat ayrıştırma ve float dönüşümü
- En ucuz, en pahalı ve ortalama fiyat KPI kartları
- Veri kaynağı durum paneli
- Dark mode destekli responsive arayüz
- Hata, boş sonuç ve kaynak erişim durumu yönetimi
- Waitress ile production-ready WSGI çalıştırma

## Teknoloji

- Python 3.11+
- Flask
- Requests
- BeautifulSoup
- Tailwind CSS
- Vanilla JavaScript
- Lucide Icons
- Waitress

## Kurulum

```bash
python -m venv .venv
```

Windows PowerShell:

```powershell
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python app.py
```

macOS/Linux:

```bash
source .venv/bin/activate
pip install -r requirements.txt
python app.py
```

Uygulama varsayılan olarak şurada çalışır:

```text
http://127.0.0.1:5000/
```

## Ortam Değişkenleri

`.env.example` dosyasını referans alabilirsiniz.

```env
HOST=0.0.0.0
PORT=5000
FLASK_DEBUG=0
GOOGLE_API_KEY=
GOOGLE_CSE_ID=
```

Google entegrasyonu opsiyoneldir. `GOOGLE_API_KEY` ve `GOOGLE_CSE_ID` tanımlanırsa uygulama resmi Google Custom Search JSON API üzerinden de sonuç toplamaya çalışır. Tanımlanmazsa arayüzde Google Custom Search için `Ayar bekliyor` durumu gösterilir.

Windows PowerShell örneği:

```powershell
$env:GOOGLE_API_KEY="your_google_api_key"
$env:GOOGLE_CSE_ID="your_custom_search_engine_id"
python app.py
```

## Production Çalıştırma

```bash
waitress-serve --listen=0.0.0.0:5000 wsgi:application
```

Alternatif:

```bash
waitress-serve --port=5000 app:app
```

## API

Arama endpoint'i:

```http
GET /api/search?q=iphone%2015%20128%20gb
```

Örnek cevap:

```json
{
  "ok": true,
  "query": "iphone 15 128 gb",
  "count": 4,
  "sources": [
    {
      "name": "Google Custom Search",
      "kind": "Official Google API",
      "status": "setup",
      "count": 0
    }
  ],
  "summary": {
    "cheapest": {
      "store": "n11",
      "priceText": "50.069,00 TL"
    },
    "mostExpensive": {
      "store": "Vatan Bilgisayar",
      "priceText": "50.499,00 TL"
    },
    "average": {
      "priceText": "50.391,50 TL"
    }
  },
  "results": []
}
```

## Proje Yapısı

```text
.
├── app.py
├── wsgi.py
├── requirements.txt
├── .env.example
├── .gitignore
├── LICENSE
└── templates/
    └── index.html
```

## Notlar

Bazı e-ticaret ve arama kaynakları anti-bot koruması, JavaScript zorunluluğu veya geçici erişim sınırlaması uygulayabilir. Bu yüzden Google tarafında resmi Custom Search API kullanımı önerilir. HTML parser'lar kaynakların sayfa yapısı değiştikçe güncellenmelidir.

## Lisans

Bu proje MIT lisansı ile lisanslanmıştır. Detaylar için [LICENSE](LICENSE) dosyasına bakın.
