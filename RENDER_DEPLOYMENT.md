# Render.com Deployment Guide

## Why Render instead of Vercel?

✅ **Unlimited Cron Jobs** (Vercel free = 1x/day, Render = unlimited)
✅ **6-hourly Token Refresh** (4x daily without restrictions)
✅ **Always-on Free Tier** (No cold starts on free)
✅ **Better Background Job Support**

---

## Deployment Steps

### Step 1: Push to GitHub

```bash
git add .
git commit -m "Ready for Render deployment"
git push origin main
```

### Step 2: Connect to Render

1. Go to https://render.com
2. Sign up with GitHub
3. Click "New +" → "Web Service"
4. Connect your GitHub repository
5. Choose your `like-api` repository

### Step 3: Configure Deployment

Render will auto-detect `render.yaml`. Set these values:

**In Render Dashboard → Environment Variables:**

```
PK_SERVER = https://clientbp.ggpolarbear.com
AUTH_URL = https://7fjwt-generator-v2.vercel.app/token
AUTH_URL_SECONDARY = https://jwt.thug4ff.xyz/token
PK_CONFIG = {"uid":"...", "password":"..."}  # From config/pk_config.json
```

### Step 4: Deploy

1. Click "Create Web Service"
2. Render will automatically detect `render.yaml`
3. Web service deploys first
4. Then cron job is created automatically

### Step 5: Verify

After deployment (5-10 minutes):

- Dashboard: `https://like-api-xxxx.onrender.com/dashboard`
- API: `https://like-api-xxxx.onrender.com/dashboard-api`
- Health: `https://like-api-xxxx.onrender.com/health-check`

Check **Render Dashboard → Crons** to verify token refresh runs every 6 hours.

---

## What render.yaml Does

```yaml
services:
  - type: web
    name: like-api
    startCommand: gunicorn --workers 4 --bind 0.0.0.0:$PORT render_wsgi:app
    
  - type: cron
    schedule: "0 */6 * * *"  # Every 6 hours
    command: curl https://$RENDER_EXTERNAL_URL/refresh-tokens
```

- Web service runs Flask app on port $PORT
- Cron job calls `/refresh-tokens` endpoint every 6 hours
- No limitations on free tier!

---

## Monitoring

In Render Dashboard:

1. **Logs** → See Flask app logs in real-time
2. **Crons** → View cron job execution history
3. **Environment** → Manage variables
4. **Usage** → Check free tier quotas (usually unlimited for this workload)

---

## Troubleshooting

**Issue: Build fails**
- Check "Logs" tab for details
- Ensure all dependencies in `requirements.txt` are correct
- Verify Python version is 3.11

**Issue: Cron doesn't run**
- Check "Events" tab in Render Dashboard
- Ensure `/refresh-tokens` endpoint is working (test manually)
- Logs show cron execution status

**Issue: Dashboard loads slowly**
- Free tier has limited resources
- Use "Upgrade" to Pro ($7/month) for better performance
- But free should work fine for this project

---

## Cost Comparison

| Platform | Cost | Cron Limit |
|----------|------|-----------|
| **Vercel Free** | $0 | 1x/day |
| **Vercel Pro** | $20/mo | Unlimited |
| **Render Free** | $0 | Unlimited ✅ |
| **Render Pro** | $7/mo | (unnecessary) |

**Recommendation:** Render Free tier is perfect for this project!

---

## Key Files for Render

```
like-api/
├── render.yaml          ← Render configuration (auto-detected)
├── render_wsgi.py       ← WSGI entry point
├── requirements.txt     ← Dependencies
├── app/
│   ├── __init__.py
│   ├── like_routes.py
│   ├── token_manager.py
│   ├── protobuf/
│   └── utils/
├── config/
│   └── pk_config.json   ← 24 accounts
└── wsgi.py              ← (optional, for local testing)
```

---

## Environment Variables Details

- **PK_SERVER**: Free Fire game server URL
- **AUTH_URL**: Primary token provider
- **AUTH_URL_SECONDARY**: Fallback token provider
- **PK_CONFIG**: JSON string of account credentials (load from `config/pk_config.json`)

To get PK_CONFIG value:
```bash
cat config/pk_config.json | tr -d '\n'
```
Then paste as environment variable string.

---

## Post-Deployment Checklist

- [ ] Dashboard loads at `/dashboard`
- [ ] Can login with secret key (or without)
- [ ] Shows 24 configured accounts
- [ ] Shows ~23 loaded tokens
- [ ] "Last Update Ago" and "Next Update In" display times
- [ ] Check Render Crons tab → "token-refresh" runs every 6 hours
- [ ] Try "Send Like" with a player UID
- [ ] Try "Refresh Tokens" button manually

---

## Going Live

Once verified on free tier:
1. Share dashboard URL with users
2. Token refresh happens automatically every 6 hours
3. No server restart needed
4. Monitor via Render Dashboard

Enjoy! 🚀
