# ٹیلیگرام چارٹ اسکینر (ٹاپ 100 کوائنز، ہر گھنٹے)

**طریقہ:** 4 گھنٹے = رجحان (بایاس) → 1 گھنٹہ = تجزیہ اور پیٹرن → 15 منٹ (یا 5 منٹ) = انٹری کنفرمیشن۔
صرف اسی گھنٹے پیغام آتا ہے جس میں ٹریڈ سیٹ اپ بنے۔ پیغام کے ساتھ ڈرائنگ والا چارٹ (پیٹرن کی مارکنگ، بریک آؤٹ، سپورٹ/ریزسٹنس، انٹری/SL/TP) اور اردو وضاحت آتی ہے۔

## GitHub پر لگانے کے مراحل
1. نئی ریپو بنائیں (**پبلک** رکھیں تاکہ فری منٹس ختم نہ ہوں؛ ٹوکن کوڈ میں نہیں، Secrets میں جائیں گے)۔
2. یہ فائلیں ریپو میں ڈالیں: `scanner_all.py`، `requirements.txt`، اور `.github/workflows/scan.yml`
   (ویب پر Add file → Create new file میں نام `.github/workflows/scan.yml` لکھیں، تو فولڈر خود بن جاتا ہے)۔
3. Settings → Secrets and variables → Actions → New repository secret:
   - `TELEGRAM_BOT_TOKEN` (BotFather سے)
   - `TELEGRAM_CHAT_ID` (آپ کا چیٹ آئی ڈی)
4. Actions ٹیب → hourly-scan → **Run workflow** سے ایک بار ٹیسٹ کریں۔ اس کے بعد ہر گھنٹے خود چلے گا۔

## سیٹنگز (scan.yml میں env)
- `MIN_SCORE` (ڈیفالٹ 55): بڑھائیں تو پیغام کم اور مضبوط، گھٹائیں تو زیادہ۔
- `ENTRY_TF`: `15m` یا `5m`
- `TOP_N`: کتنے کوائن (100)
- `MAX_ALERTS` (ڈیفالٹ 8): ایک گھنٹے میں زیادہ سے زیادہ پیغام
- `ALLOW_COUNTERTREND=1`: 4 گھنٹے کے رجحان کے خلاف سیٹ اپ بھی آنے دیں
- `UNIVERSE=volume`: مارکیٹ کیپ کی بجائے والیوم کے حساب سے ٹاپ 100

## کیا کیا پکڑتا ہے
- **چارٹ پیٹرن:** Head & Shoulders / Inverse، Double Top/Bottom، Bull/Bear Flag، Bullish/Bearish Pennant، Symmetrical/Ascending/Descending Triangle، Rising/Falling Wedge، Rectangle، Cup & Handle، Rounding Bottom/Top، Diamond Top/Bottom
- **کینڈل:** Engulfing، Hammer/Inverted Hammer، Shooting Star/Hanging Man، Morning/Evening Star، Doji (Dragonfly/Gravestone/Long-legged)، Three White Soldiers/Black Crows، Tweezer Top/Bottom، Harami، Piercing Line/Dark Cloud
- **سپورٹ/ریزسٹنس/ٹرینڈ:** S/R بریک آؤٹ، Breakout & Retest (S/R Flip)، False Breakout، Trendline Break، Channel Breakout، Range Expansion، Compression
- **SMC:** BOS / CHoCH / MSS، Liquidity Sweep (Equal Highs/Lows)، Order Block، Mitigation Block، Breaker Block، Fair Value Gap، Wyckoff Spring / Upthrust (Accumulation / Distribution)

## اسکور کیسے بنتا ہے
ہر سگنل کا بنیادی اسکور + 4H رجحان کے ساتھ ہو تو +20 (خلاف ہو تو −30 اور رد) + سپورٹ/ریزسٹنس پر ہو تو +10 + ہر اضافی ملتا جلتا سگنل +8 (زیادہ سے زیادہ +24) + 15m کنفرمیشن +15۔ `MIN_SCORE` سے کم والے نہیں بھیجے جاتے۔

## اہم باتیں
- الرٹ صرف **آخری مکمل 1 گھنٹے کی کینڈل** پر بننے والے سگنل کا آتا ہے، اس لیے ایک ہی سگنل دوبارہ نہیں آتا۔
- یہ تعلیمی تجزیہ ہے، مالی مشورہ نہیں۔ پہلے چھوٹے سائز یا ڈیمو پر آزمائیں۔


## Final state (2026-12-23)
- **Swing (the only strategy with a positive backtest):** 1D (20-day high break + EMA200, stop 3xATR trailing) and 12H (40 candles, K=4). Long and short signals, reports twice a day (04:03 and 16:03 Dubai). Paper-trade first (trade journal).
- **Intraday pattern alerts (learning only):** 12H trend -> 4H bias (+EMA 20/50/200 stack) -> 1H/2H pattern (+EMA stack) -> 15m confirmation (+EMA 20/50). Every alert carries a "LEARNING ALERT" line. Backtests of patterns, bias timeframes, EMA, RSI and pullback entries found no edge after fees.
- Backtest flags: `--backtest`, `--trend`, `--bias`, `--port`, `--pb`, `--entry`.
- Scheduling: three cron triggers per hour; `last_run.txt` makes sure only the first one scans.
