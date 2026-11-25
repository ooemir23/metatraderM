# MevO — MT5 İşlem Asistanı

MetaTrader 5 hesabın için web paneli ve yapay zekâ destekli işlem asistanı. Hesabını ve pozisyonlarını izler,
geçmiş işlemlerinden ders çıkarır, canlı piyasada fırsat tarar ve istersen seçtiğin risk moduna göre otomatik
işlem açar.

## Özellikler
- **Hesap özeti:** Bakiye, özsermaye, açık K/Z ve bugünkü sonuç; tutarlar hesabın para biriminde gösterilir.
- **Pozisyonlar:** Açık ve kapalı pozisyonlar ayrı sekmelerde; açık pozisyonlarda SL/TP değiştirme, kısmi veya
  tam kapatma.
- **Yeni emir:** Sembol, yön, lot, SL ve TP ile piyasa emri; gönderilmeden önce onay istenir.
- **İşlem analizi:** Kazanma oranı, net sonuç, profit factor, en büyük düşüş; sembol ve saat kırılımları; intikam
  işlemi, stopsuz zarar ve büyük lot hataları.
- **MevO koç:** Geçmişinden öğrendiği dersler, sohbet ve açık pozisyonlar için canlı tavsiye (DeepSeek).
- **Fırsat taraması:** Seçili semboller için AL/SAT/BEKLE kararı, SL/TP seviyeleri, güven skoru ve geçmişinden
  bağımsız teknik görüş.
- **Otopilot:** Seçilen risk moduna göre yüksek güvenli fırsatlarda otomatik işlem; günlük zarar sınırında kendini
  kapatır.

## Risk modları
| Mod | Lot | En fazla lot | En fazla pozisyon | Günlük zarar sınırı | En düşük güven | Zaman dilimleri |
|---|---|---|---|---|---|---|
| Çılgın | 0.15 | 0.50 | 5 | 1200 | %55 | M5 / M15 |
| Riskli | 0.10 | 0.30 | 4 | 800 | %65 | M5 / H1 |
| Normal | 0.05 | 0.20 | 3 | 500 | %75 | M15 / H1 |
| Garantici | 0.03 | 0.10 | 2 | 300 | %82 | M15 / H4 |
| Güvenli | 0.02 | 0.05 | 1 | 150 | %88 | H1 / H4 |

Değerler moddan sonra panelde ayrıca değiştirilebilir.

## Kurulum
1. `.env.example` dosyasını `.env` olarak kopyala ve doldur:
   - `DASHBOARD_USER`, `DASHBOARD_PASSWORD`: panel girişi (şifre zorunlu).
   - `MT5_LOGIN`, `MT5_PASSWORD`, `MT5_SERVER`: MT5 hesabı.
   - `VNC_PASSWORD`: MT5 konteynerinin masaüstü şifresi.
   - `DEEPSEEK_API_KEY`: MevO koç ve fırsat taraması için.
   - `MT5_TICK_CLOCK_OFFSET_SECONDS`: boş bırak; broker saati canlı fiyatlardan bulunur.
2. Başlat:
   ```
   docker compose up -d --build
   ```
   - `metatrader5`: MT5 terminali ve rpyc köprüsü (`start.sh`, port 8001, yalnız iç ağda).
   - `web-dashboard`: MevO paneli, `http://127.0.0.1:8000`.
3. Dokploy ile yayın:
   ```
   docker compose -f docker-compose.yml -f compose.dokploy.yml up -d --build
   ```

## Proje yapısı
| Dosya | Görev |
|---|---|
| `app/main.py` | FastAPI uygulaması: giriş, oturum, API uçları |
| `app/static/index.html` | Panel arayüzü |
| `app/mt5_connector.py` | MT5 köprüsü: geçmiş, canlı piyasa verisi, emir, SL/TP |
| `app/analyzer.py` | Kapalı işlem istatistikleri ve hata analizi |
| `app/ai_coach.py` | DeepSeek: öğrenme, sohbet, fırsat taraması, pozisyon tavsiyesi |
| `app/position_coach.py` | Açık pozisyonlar için kural tabanlı değerlendirme |
| `app/autopilot.py` | Otopilot döngüsü |
| `app/coach_db.py` | SQLite: ayarlar, risk modları, dersler, mesajlar, loglar |

## Test
```
pip install -r requirements-dev.txt
python -m pytest -q
```

## Güvenlik
- Panel şifresiz açılmaz; 5 hatalı girişte o adres 5 dakika kilitlenir. Oturum çerezi 30 gün geçerlidir.
- MT5 köprüsü ve panel yalnız `127.0.0.1` üzerinden yayınlanır; dışarıya HTTPS ters proxy (Dokploy/traefik)
  ile açılır.
- `.env` ve `coach.db` depoya eklenmez.
