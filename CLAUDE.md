# MevO — proje kuralları

MevO, bir MT5 hesabının web paneli ve DeepSeek destekli işlem asistanıdır (FastAPI + tek sayfa arayüz, MT5'e rpyc).

## Kalıcı kural: her şey MetaTrader 5 ile birebir aynı
İstenen her özellik, hesap ve davranış MT5 ile birebir aynı olmalı. Kullanıcı ayrıca söylemese de geçerlidir.
1. **Önce MT5'te nasıl çalıştığını belirle.** MT5 terminali, MQL5 dokümantasyonu ya da MT5'in hazır gösterge
   kaynak kodu esastır. Emin değilsen araştır; tahmin etme.
2. **Kendi formülünü uydurma.** Gösterge, K/Z, marj, swap, lot, SL/TP, emir türü, zaman ve gün hesabı MT5'in
   tanımıyla aynı olmalı. Mümkünse değeri MT5'ten al (`symbol_info`, `copy_rates_*`, `order_calc_profit`,
   `order_calc_margin`, `order_check`).
3. **Göstergeler** (`mt5_connector.REMOTE_SCRIPT`):
   - EMA = iMA MODE_EMA, ilk fiyatla başlar. RSI = iRSI (Wilder), yuvarlama yalnız ekranda.
     ATR = iATR, True Range'in basit ortalaması.
   - Tüm geçmişte hesaplanır (`HISTORY_BARS = 500`), yalnız kapanmış mumla (`copy_rates_from_pos(..., 1, ...)`).
4. **Mumlar Bid fiyatıdır, saatler broker sunucu saatidir.**
5. **Broker saati sabit değildir** (kış UTC+2, yaz UTC+3). `MT5_TICK_CLOCK_OFFSET_SECONDS` ayarlıysa o, değilse
   canlı fiyatlardan bulunur (`_server_clock`: son 5 dakikadaki her Market Watch fiyatı tam saatlik bir fark önerir,
   çoğunluk kazanır). Sabit bir saat farkı yazma. Bir sembol kapalı sayılınca otopilot loguna sebebi yazılır
   (fiyat yaşı, işlem modu, saat kaynağı).
6. **Emirler:** Alış Ask'tan açılır, Bid'den kapanır; lot `volume_min/max/step` ile hizalanır. Piyasanın açık
   olup olmadığına broker karar verir; `market_open` = işlem modu FULL/LONGONLY/SHORTONLY ve tick 10 dakikadan
   yeni. Kripto 7/24 açıktır.
7. MT5'te olmayan güvenlik korumaları (günlük zarar sınırı, lot/pozisyon sınırları, risk modları) MT5 kuralının
   yerine geçmez, ona ek çalışır. MT5'ten farklı bir davranış eklemeden önce kullanıcıya söyle ve onay al.

## Yapı
- `app/main.py`: FastAPI, giriş (çerez `mt5_coach_session`, 5 hatalı girişte 5 dk kilit), API uçları.
  - Kullanıcılar `coach_db.users` tablosunda (PBKDF2). İlk yönetici `DASHBOARD_USER/PASSWORD`'dan bir kez oluşur;
    `DASHBOARD_RESET_PASSWORD=1` onu env şifresine döndürür. Çerez imzası kullanıcının `pw_changed_at` değerini de
    içerir: şifre değişince eski oturumlar düşer. İmza anahtarı `kv_settings.session_secret` (rastgele).
  - Roller: `admin` (MT5 hesabı ve kullanıcı yönetimi, `require_admin`) ve `user`. Emir logları kullanıcı adını yazar.
  - MT5 hesap değişimi (`/api/mt5/accounts/switch`): `autopilot._scan_lock` altında `mt5.login` + doğrulama;
    başarısızsa önceki hesaba dönmeye çalışır. Başarılıysa otopilot kapatılır, fırsatlar temizlenir. Kayıtlı hesap
    `mt5_accounts` tablosunda; aktif hesap `kv mt5_active_account` → açılışta `connector.use_account`, terminal başka
    hesaba kayarsa `_ENFORCE_LOGIN` ile yeniden giriş yapılır.
- `app/static/index.html`: tüm arayüz (tek dosya, çerçevesiz JS). Tutarlar hesabın para birimiyle gösterilir.
  Sayfa `Cache-Control: no-cache` ile gelir. `api()` her isteğe `X-MevO-UI` sürüm başlığı ekler; `/api/dashboard`
  başlıksız/eski sürümlü isteğe 409 + `Clear-Site-Data: "cache"` döner (tarayıcıda kalmış eski sayfa "yenileyin" der).
  Arayüz ile API uyumsuz hâle gelirse `UI_VERSION`'ı hem `index.html`'de hem `main.py`'de birlikte artır.
- `app/mt5_connector.py`: `REMOTE_SCRIPT` MT5 tarafında (rpyc) çalışır; `app.*` modüllerini içe aktaramaz ve
  içinde `"""` kullanılamaz (yorum için `#`). `MT5Connector` her çağrıda yeni bağlantı açar.
- `app/position_coach.py`: açık pozisyon kuralları (`status`, `severity`, `quick_action`). Arayüz `quick_action`
  varsa ya da `severity` warn/danger ise kartı "Düzenle" ile işaretler ve pozisyon+durum başına bir kez ses çalar
  (`alertPositions`, oturum içinde `sessionStorage`). Açık pozisyonlar için yapay zekâ yorumu yoktur.
- `app/ai_coach.py`: DeepSeek çağrıları. Fırsatlarda SL/TP yönle doğrulanır (BUY: sl < ask < tp, SELL:
  tp < bid < sl), uymazsa ya da piyasa kapalıysa BEKLE. Spread sembolün kendi tipik spread'i
  (`spread_vs_typical`) ve ATR oranıyla (`spread_atr_pct`) değerlendirilir, semboller arası puan karşılaştırılmaz.
- Varsayılan mum H1 (giriş) / H4 (trend). Elle taramada mum `/api/opportunities/scan?entry_tf=&trend_tf=` ile
  seçilir, otopilot ayarını değiştirmez.
- `app/autopilot.py`: risk moduna göre tarar; güven ≥ mod eşiği, sembolde açık MevO pozisyonu yok ve pozisyon
  sınırı dolmamışsa emir açar (magic `202611`, yorum `MevO Auto`). Günlük zarar (tüm hesap) sınıra gelince
  otopilotu kapatır.
- `app/coach_db.py`: SQLite (`COACH_DB_PATH`, Docker'da `/config/coach.db`); risk modları `RISK_MODES`.
- `app/analyzer.py`: kapalı işlem istatistikleri; kaynak etiketi açılış deal'inin magic ve yorumundan (`trade_source`).
  Panel emirlerinin hepsi magic `202611`; yoruma göre: `MevO Auto` → MevO (otopilot), `MevO Firsat` → Fırsat Manuel,
  `MevO Manuel`/`MevO Panel` → Panel Manuel. Otopilot pozisyon sınırı bu üçünü birlikte sayar.

## Ortam
`DASHBOARD_USER`, `DASHBOARD_PASSWORD`, `DASHBOARD_RESET_PASSWORD`, `MT5_HOST`, `MT5_PORT`, `MT5_LOGIN`, `MT5_PASSWORD`, `MT5_SERVER`,
`MT5_TICK_CLOCK_OFFSET_SECONDS`, `DEEPSEEK_API_KEY`, `COACH_DB_PATH`. API anahtarı ve şifreler koda yazılmaz.

## Test ve yayın
- Her MT5 davranışı için MT5 değeriyle karşılaştıran test ekle: `python -m pytest -q`
  (`tests/test_mt5_connector_remote.py`, uzak betiği sahte MT5 ile çalıştırır).
- Yayın: Dokploy, `docker-compose.yml` + `compose.dokploy.yml`. GitHub'a göndermek canlıyı güncellemez;
  Dokploy'da yeniden dağıtım gerekir.
