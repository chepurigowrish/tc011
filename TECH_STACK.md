# TradeConnect — Technology Stack & Architecture

## 1. Overview
**TradeConnect** is a B2B Import/Export platform connecting Exporters, Importers, and Admins with real-time tariff intelligence, live AIS maritime ship tracking, and an AI TradeBot powered by local Ollama.

---

## 2. Frontend Technologies (`frontend/`)

| Layer | Technology / Library | Version | Purpose |
| :--- | :--- | :--- | :--- |
| **UI Framework** | React | `19.2.0` | Component-based SPA for Landing, Exporter, Importer, and Admin dashboards |
| **DOM Renderer** | React DOM | `19.2.0` | Browser DOM rendering |
| **Build Tool & Dev Server** | Vite + `@vitejs/plugin-react` | `7.3.1` / `5.1.1` | Fast HMR dev server (`localhost:5173`/`5174`), `/api` proxy, production bundling (`dist/`) |
| **Routing** | `react-router-dom` | `7.13.1` | Client-side routing (`/`, `/exporter`, `/importer`, `/admin`, `/admin-login`) |
| **Client Auth** | Firebase Web SDK (`firebase`) | `10.8.0` | Email/Password and Google OAuth authentication |
| **Charts** | `chart.js` + `react-chartjs-2` | `4.5.1` / `5.3.1` | Bar, Line, and Doughnut charts for tariffs, FTAs, and trade analytics |
| **Maps & Tooltips** | `react-simple-maps`, `react-tooltip`, OpenStreetMap Embed | `3.0.0` / `5.30.0` | Map visualizations and live AIS vessel location pins |
| **Styling & Fonts** | Custom CSS + Google Fonts (`Bebas Neue`, `Barlow`, `Barlow Condensed`) | — | Dark navy & gold theme (`index.css`, `App.css`) |
| **Linting** | ESLint (`@eslint/js`, `eslint-plugin-react-hooks`, `eslint-plugin-react-refresh`) | `9.39.1` | Code quality and React Hooks checks |
| **Deployment Configs** | Netlify (`netlify.toml`, `public/_redirects`) & Vercel (`frontend/vercel.json`) | — | Static SPA hosting & client-side route rewrites |

---

## 3. Backend Technologies (Root Python Server)

| Layer | Technology / Library | Version | Purpose |
| :--- | :--- | :--- | :--- |
| **Language & Runtime** | Python (`env` virtual environment) | `3.11.9` | Backend API and service orchestration |
| **Web Framework** | Flask | `3.1.3` | REST API server (`app.py`, port `5000`) and static `frontend/dist` serving |
| **CORS** | Flask-CORS | `5.0.0` | Cross-origin support between Vite frontend and Flask backend |
| **Database & Admin Auth** | `firebase-admin` (Cloud Firestore + Firebase Auth) | `7.3.0` | Stores `users`, `orders`, `import_requests`, `meetings`; verifies/creates users |
| **Local AI / LLM** | Ollama (`http://localhost:11434/api/chat`) | `v0.1.48` | Local LLM runtime powering TradeBot |
| **LLM Model** | `tinyllama` | `1.1B` | Answers user queries grounded with live RAG context (`tradebot_service.py`) |
| **Concurrency & HTTP** | Python `urllib.request` + `concurrent.futures.ThreadPoolExecutor` | Stdlib | Parallel API calls with TTL caching |

---

## 4. Live External APIs & Data Integrations

| Feature | Data Source / API | Module |
| :--- | :--- | :--- |
| **Live UK Tariffs & HS Lookup** | GOV.UK HMRC Trade Tariff API v2 (`trade-tariff.service.gov.uk/api/v2`) | `tariff_service.py` |
| **Live EU (France) Tariffs** | EU TARIC / XI Trade Tariff API v2 (`trade-tariff.service.gov.uk/xi/api/v2`) | `tariff_service.py` |
| **US / Canada / Australia Tariffs** | USITC HTS probe + 2026 Reference & ECTA Schedules | `tariff_service.py` |
| **Live Exchange Rates (FX)** | ExchangeRate-API (`open.er-api.com/v6/latest/USD`) | `tariff_service.py` |
| **Live Ship Tracking (AIS)** | Fintraffic Digitraffic Marine AIS API (`meri.digitraffic.fi/api/ais/v1`) | `ais_service.py` |
| **General Web Knowledge** | DuckDuckGo Instant Answer API & Wikipedia REST/OpenSearch API | `tradebot_service.py` |
