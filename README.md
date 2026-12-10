# Lead_Outreach_Automatizer

Bağımsız B2B Lead Keşif, Puanlama ve Soğuk E-posta Otomasyon & CRM Sistemi.

## Modüller
- **`lead_engine/`**: Google Maps (Apify) ve Apollo/LeadMash CSV verilerini web + DNS/MX taramasıyla 100 üzerinden puanlayan ve en üst %35 karar verici listesini çıkaran motor.
- **`outreach_app/`**: Çoklu e-posta hesabı yönetimi (Gmail OAuth2 + SMTP/IMAP), Taslak & Onay Kuyruğu, Birleşik Gelen Kutusu, 6 alanlı Takip Paneli, MillionVerifier tek seferlik doğrulama, 1. Gün A/B testi ve Raporlama paneli.

## Kurulum & Çalıştırma
```powershell
pip install -r requirements.txt
copy .env.example .env
# .env içine APIFY_API_TOKEN ve GEMINI_API_KEY ekleyin
.\baslat.bat
```
Web arayüzü: `http://127.0.0.1:8050`
