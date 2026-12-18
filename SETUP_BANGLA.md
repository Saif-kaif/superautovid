# SuperAutovid — বাংলা সেটআপ গাইড

SuperAutovid নিজে থেকে বাংলা শর্ট ভিডিও বানায়: টপিক → স্ক্রিপ্ট → নারী কণ্ঠ → আসল ভিডিও ক্লিপ → Telegram-এ রিভিউ → `upload` লিখলে YouTube-এ আপলোড।

## Autovid-এর চেয়ে যা উন্নত

| বিষয় | Autovid | SuperAutovid |
|---|---|---|
| ভয়েস | প্রতি দৃশ্যে আলাদা রিকোয়েস্ট (Gemini-এর ফ্রি কোটা দ্রুত শেষ) | পুরো ন্যারেশন **এক রিকোয়েস্টে**, তারপর বিরতি দেখে দৃশ্য অনুযায়ী ভাগ |
| কণ্ঠ | Kore | উষ্ণ নারী কণ্ঠ (Sulafat), গল্প বলার ভঙ্গিতে |
| ব্যাকআপ ভয়েস | ElevenLabs, Edge | **Sarvam Bulbul (Ishita/Shreya)**, ElevenLabs, Edge |
| ভিজ্যুয়াল | AI ছবি | **Pixabay থেকে আসল ভিডিও ক্লিপ** (না পেলে ছবি) |
| স্ক্রিপ্ট ব্যাকআপ | শুধু Gemini | Gemini → Groq → OpenRouter |

## ধাপ ১ — নতুন GitHub repo
1. github.com → **+** → **New repository** → নাম `superautovid` → **Private** → Create।
2. **uploading an existing file** লিংকে ক্লিক করে এই ফোল্ডারের **ভেতরের সব কিছু** আপলোড করুন (ফোল্ডারটা নিজে না)।
3. Code পেজে `.github` ফোল্ডার আছে কি না দেখুন। না থাকলে Windows-এ **View → Show → Hidden items** চালু করে আবার আপলোড করুন।

## ধাপ ২ — `config.yaml`-এ নিজের নাম
`YOUR CHANNEL NAME` আর `@your_handle` বদলে নিজের চ্যানেলের নাম দিন।

## ধাপ ৩ — API key নিন আর Secret হিসেবে বসান
বসানোর জায়গা: **Settings → Secrets and variables → Actions → New repository secret**

| Secret-এর নাম | কোথা থেকে | দরকার? |
|---|---|---|
| `GEMINI_API_KEY` | aistudio.google.com → Get API key | ✅ লাগবেই (স্ক্রিপ্ট + প্রধান ভয়েস) |
| `TELEGRAM_BOT_TOKEN` | Telegram-এ @BotFather → `/newbot` | ✅ লাগবেই |
| `TELEGRAM_CHAT_ID` | নিজের বটে `hi` পাঠিয়ে `api.telegram.org/bot<TOKEN>/getUpdates` | ✅ লাগবেই |
| `PIXABAY_API_KEY` | pixabay.com/api/docs (লগইন করলে key দেখায়) | ✅ আসল ভিডিও ক্লিপের জন্য |
| `SARVAM_API_KEY` | dashboard.sarvam.ai → সাইন আপ → API Keys | ⭐ সুপারিশকৃত (ভালো ব্যাকআপ ভয়েস) |
| `GROQ_API_KEY` | console.groq.com → API Keys | ঐচ্ছিক (স্ক্রিপ্ট ব্যাকআপ) |
| `OPENROUTER_API_KEY` | openrouter.ai → Keys | ঐচ্ছিক (স্ক্রিপ্ট ব্যাকআপ) |
| `ELEVENLABS_API_KEY` | elevenlabs.io | ঐচ্ছিক |
| `YT_CLIENT_ID`, `YT_CLIENT_SECRET`, `YT_REFRESH_TOKEN` | Google Cloud OAuth (API_CONNECTION_PROCESS_AND_TELEGRAM_BOT_SETUP.md সেকশন ৬) | YouTube আপলোডের জন্য |

একই key Autovid-এ ব্যবহার করে থাকলে এখানেও সেটাই বসাতে পারেন। কোনো key না দিলে সেই সার্ভিস নিজে থেকেই বাদ পড়বে।

## ধাপ ৪ — Variable আর অনুমতি
1. একই পেজে **Variables** ট্যাব → **New repository variable** → Name `TELEGRAM_POLLING_ENABLED`, Value `true`।
2. **Settings → Actions → General → Workflow permissions → Read and write permissions** → Save।

## ধাপ ৫ — টেস্ট
**Actions** → workflow চালু করুন → **Daily video** → **Run workflow**। কিছুক্ষণ পর Telegram-এ রিভিউ ভিডিও আসবে। লগে যা দেখলে বুঝবেন ঠিক চলছে:
- `TTS: Gemini narration split into N scenes` → এক রিকোয়েস্টের ভয়েস কাজ করেছে
- `Pixabay video: ...` → আসল ক্লিপ এসেছে
- `voice: Gemini one-call mode failed` → Gemini-এর আজকের কোটা শেষ, তখন Sarvam বা Edge ব্যবহার হবে

YouTube privacy এখন `private`। সব ঠিক চললে `config.yaml`-এ `privacy: public` করুন।

## ভয়েস নিয়ে সৎ তথ্য
- **Gemini TTS** ফ্রিতে দিনে প্রায় ১০টা রিকোয়েস্ট দেয়। SuperAutovid একটা ভিডিওতে মাত্র ১টা খরচ করে।
- **Sarvam**-এর কণ্ঠ খুব স্বাভাবিক, কিন্তু শুধু শুরুর ফ্রি ক্রেডিটটুকুই ফ্রি। ক্রেডিট শেষ হলে Edge ব্যবহার হবে।
- **Edge** একদম ফ্রি আর সীমাহীন, তবে একটু যান্ত্রিক শোনায়।
- কণ্ঠ বদলাতে `config.yaml`-এ `gemini_voice_name` (Sulafat, Aoede, Leda, Kore) বা `sarvam_speakers` বদলান।

## ক্লিপ নিয়ে
ভিডিওর description-এ "Videos: Pixabay" লিখে দেওয়া ভালো। ক্লিপ বন্ধ করতে `config.yaml`-এ `clips: enabled: false` দিন।
