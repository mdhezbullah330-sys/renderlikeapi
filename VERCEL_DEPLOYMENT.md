# Vercel Deployment Guide

## Deployment Instructions

### Step 1: Prepare the Project
✅ Done! Project is ready. ZIP file: `like-api-vercel.zip` (26KB)

### Step 2: Set up Environment Variables on Vercel

Go to Vercel Dashboard → Project Settings → Environment Variables and add:

```
PK_SERVER = https://clientbp.ggpolarbear.com
PK_CONFIG = {"uid":"...", "password":"..."}  # Your accounts JSON (from config/pk_config.json)
AUTH_URL = https://7fjwt-generator-v2.vercel.app/token
AUTH_URL_SECONDARY = https://jwt.thug4ff.xyz/token
```

### Step 3: Deploy to Vercel

#### Option A: GitHub Integration (Recommended)
1. Push this repository to GitHub
2. Connect GitHub to Vercel
3. Select repository → Deploy

#### Option B: Vercel CLI
```bash
npm i -g vercel
vercel login
vercel deploy --prod
```

#### Option C: Drag & Drop (Manual Upload)
1. Go to https://vercel.com/new
2. Drag and drop the `like-api-vercel.zip` file
3. Configure environment variables in the modal
4. Click Deploy

### Step 4: Verify Deployment

After deployment, you'll get a URL like: `https://like-api-xxx.vercel.app/`

Test endpoints:
- Dashboard: `https://like-api-xxx.vercel.app/dashboard`
- API: `https://like-api-xxx.vercel.app/dashboard-api`
- Health: `https://like-api-xxx.vercel.app/health-check`

### Step 5: Configure Cron Jobs

The `/refresh-tokens` endpoint will run automatically every 6 hours (0 */6 * * *).

To verify cron jobs are running, check Vercel Dashboard → Crons.

## Important Notes

✅ `.venv` folder is excluded (Vercel installs from requirements.txt)
✅ `api/index.py` is the entry point (Vercel best practice)
✅ `.vercelignore` excludes unnecessary files (faster builds)
✅ All 24 accounts from `config/pk_config.json` will be loaded
✅ Auto-refresh every 6 hours configured
✅ Login persistence with localStorage works on edge

## Troubleshooting

If deployment fails:
1. Check build logs in Vercel Dashboard
2. Ensure all environment variables are set
3. Verify `requirements.txt` has all dependencies
4. Check that Python version is 3.11 or higher

## File Structure Expected by Vercel

```
like-api/
├── api/
│   └── index.py          ← Entry point
├── app/
│   ├── __init__.py
│   ├── like_routes.py
│   ├── token_manager.py
│   ├── protobuf/
│   └── utils/
├── config/
│   └── pk_config.json
├── requirements.txt
├── vercel.json
├── .vercelignore
└── wsgi.py
```
