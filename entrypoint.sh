#!/bin/sh
# Instagram and TikTok change often; a fresh yt-dlp fixes most breakages.
if [ "${AUTO_UPDATE:-true}" = "true" ]; then
  echo "Updating yt-dlp and gallery-dl..."
  pip install -q -U yt-dlp gallery-dl || echo "Update failed, using bundled versions"
fi
exec uvicorn main:app --host 0.0.0.0 --port 8000 --proxy-headers --forwarded-allow-ips='*'
