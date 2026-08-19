# Free Fire Like API

This API allows you to automatically send likes to **Free Fire profiles** using guest accounts with advanced token management and an animated dashboard.

---

## ✨ Key Features

- 🔄 **Round-Robin Auth** - Distributes requests across multiple token providers for load balancing
- 📊 **Animated Dashboard** - Beautiful real-time monitoring UI with login access
- ⏱️ **Smart Token Refresh** - Auto-refresh every 6 hours, with Vercel Cron support
- 🔐 **Optional Security** - Secret key authentication for token refresh (optional/public by default)
- ⚡ **Parallel Processing** - Multi-threaded token fetching with connection pooling
- 🔁 **Automatic Retry** - Fallback to secondary auth providers on failure

---

## 🚀 Quick Start

Follow these steps to set up and run the API:

1. **Create and activate a virtual environment** (recommended):
    ```bash
    python -m venv venv
    ```
    - On Windows:
      ```bash
      venv\Scripts\activate
      ```
    - On Linux/macOS:
      ```bash
      source venv/bin/activate
      ```

2. **Install Python dependencies**:
    Make sure you have a `requirements.txt` file in your project directory. If not, you can generate it with:
    ```bash
    pip freeze > requirements.txt
    ```
    Then install the dependencies:
    ```bash
    pip install -r requirements.txt
    ```
    *Typical dependencies include `Flask`, `aiohttp`, `requests`, `pycryptodome`, `cachetools`, `python-dotenv`.*

3. **Set the `PK_CONFIG` environment variable** to a JSON array of guest accounts.
   Keep credentials in deployment environment variables rather than tracked files.

4. **Run the Flask app**:
    ```bash
    flask run 
    ```

---

## ⚙️ Prerequisites

Before using this API, you must **create Free Fire guest accounts**. Please refer to the previous tutorial video for detailed steps.

---
## 📁 Configuration Details

The API uses region-specific JSON files to manage guest accounts.

### `PK_CONFIG`

- **Used for**: Guest accounts for the configured PK server.
- **Format**:
```json
[
  {
    "uid": "YOUR_UID_1",
    "password": "YOUR_PASSWORD_1"
  },
  {
    "uid": "YOUR_UID_2",
    "password": "YOUR_PASSWORD_2"
  }
]
```

---

> Replace `"YOUR_UID_X"` and `"YOUR_PASSWORD_X"` with deployment environment values.

---

## 🖥️ API Endpoints

### `GET /like`

**Description**: Sends a "like" to a specific Free Fire profile.

**Query Parameters**:
- `uid` (required): The numeric UID of the player to like.

#### Example Request:
```http
GET /like?uid=1234567890
```

#### Example Response:
```json
{
  "player": "PlayerName",
  "uid": "1234567890",
  "likes_before": 100,
  "likes_after": 105,
  "likes_added": 5,
  "server_used": "PK",
  "status": 1,
  "message": "Likes added successfully"
}
```

---

### `GET/POST /refresh-tokens`

**Description**: Force-refresh all cached tokens (public by default, optional authentication).

**Headers** (Optional):
- `X-Refresh-Key` or `Authorization: Bearer <key>` (only required if `ALLOW_KEYLESS_REFRESH=false`)

**Response (Status 200 - Success):**
```json
{
  "status": "healthy",
  "configured_accounts": 5,
  "loaded_tokens": 5,
  "servers": {
    "PK": {"configured": 5, "loaded": 5}
  },
  "timestamp": "2025-01-15T10:30:00Z"
}
```

**Response (Status 401 - Unauthorized):**
```json
{
  "status": "unauthorized",
  "error": "Valid refresh key required"
}
```

---

### `GET /dashboard`

**Description**: Access the beautiful animated dashboard UI to monitor API status.

**Features:**
- 🔐 Optional secret key login
- 📊 Real-time token status and account counts
- ⏱️ Last update and next update countdown timers
- 🔄 Manual token refresh button
- 📈 Server-specific status breakdown
- 🎨 Smooth animations and responsive design

**Access:**
```
https://your-api.com/dashboard
```

---

### `GET /dashboard-api`

**Description**: API endpoint for dashboard data (returns detailed status with timing information).

**Response:**
```json
{
  "status": "healthy",
  "current_timestamp": 1705316400,
  "total_configured_accounts": 5,
  "total_loaded_tokens": 5,
  "server_details": {
    "PK": {
      "configured_accounts": 5,
      "loaded_tokens": 5,
      "last_refresh": 1705315600,
      "next_refresh": 1705319200
    }
  },
  "server_timings": {
    "PK": {
      "last_refresh_ago_seconds": 800,
      "next_refresh_in_seconds": 3400,
      "last_refresh_timestamp": 1705315600,
      "next_refresh_timestamp": 1705319200
    }
  },
  "timestamp": "2025-01-15T10:30:00Z"
}
```

---

### `GET /health-check`

**Description**: Check API health and token status.

#### Response:
```json
{
  "status": "healthy",
  "servers": {"PK": true},
  "configured_accounts": 5,
  "loaded_tokens": 5,
  "server_details": {
    "PK": {"configured_accounts": 5, "loaded_tokens": 5}
  },
  "timestamp": "2025-01-15T10:30:00Z"
}
```

---

## 🚀 Vercel Deployment

### Setup Steps:

1. **Push to GitHub** (if not already):
   ```bash
   git push origin main
   ```

2. **Connect to Vercel**:
   - Go to [vercel.com](https://vercel.com) and create a new project
   - Import this repository
   - Select **Other** as the framework (Vercel will auto-detect Python)

3. **Set Environment Variables** in Vercel Project Settings:
   ```
   PK_CONFIG=[{"uid":"YOUR_UID_1","password":"YOUR_PASSWORD_1"},...]
   CRON_SECRET=your_optional_secret_key_here
   SESSION_SECRET=your_optional_secret_key_here
   ALLOW_KEYLESS_REFRESH=true
   ```

4. **Enable Cron** (already configured in `vercel.json`):
   - The `/refresh-tokens` endpoint runs automatically every 6 hours via Vercel Cron
   - Public access is enabled by default (`ALLOW_KEYLESS_REFRESH=true`)
   - Keeps tokens fresh even during idle periods

### Features in Production:

#### 🔄 Round-Robin Authentication
- Requests are distributed across multiple auth providers for load balancing
- If one provider fails, automatically falls back to the next
- Each account cycles through different auth servers for resilience

#### 📊 Public Dashboard
- Access at: `https://your-api.vercel.app/dashboard`
- Optional secret key login (leave empty for public access)
- Real-time monitoring of token status and account counts
- Countdown timers showing when tokens will auto-refresh

#### ⏱️ Smart Token Refresh
- **Auto-refresh**: Tokens cache for 7 hours, refresh every 6 hours
- **Vercel Cron**: `/refresh-tokens` called every 6 hours to keep instance warm
- **On-demand**: Manual refresh button in dashboard or API call
- **Cold start**: First request after instance sleep automatically refreshes tokens

### Token Refresh Strategy:

- **Auto-refresh**: Tokens refresh after 6 hours of caching
- **Vercel Cron**: Calls `/refresh-tokens` every 6 hours to warm up the serverless instance
- **On-demand**: Call `/refresh-tokens` (no authentication required by default) for immediate refresh
- **Cold start**: First request after instance sleep will trigger token refresh automatically

### Important Notes:

- **Never commit credentials**: Always use environment variables for `PK_CONFIG`
- **Response includes only account data**: No credit or billing info is returned
- **Automatic deduplication**: Credentials are deduplicated by UID
