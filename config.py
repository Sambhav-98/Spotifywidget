# --- App identity (baked in, end users never need to touch this) ---
# This is the widget's own registered Spotify app. Since the app uses the
# PKCE auth flow (no client secret), the Client ID isn't a secret - it's
# just a public identifier for "this app", safe to ship in a distributed exe.
# Each person who runs the widget still logs in with their own Spotify
# account via Spotify's own login page; this ID never grants access to
# anyone's account by itself.
CLIENT_ID = "3a5265b1c53543fba8479a95812f8f24"

# This must exactly match a Redirect URI registered on the app in the
# Spotify dashboard.
REDIRECT_URI = "http://127.0.0.1:8888/callback"
