#!/usr/bin/env bash
# Runs the whole farm in one container: hub + admin screen + the router in front. If any of them dies the container
# exits, so the host's restart policy brings everything back (a half-alive farm is worse than a restarted one).
set -u
export PORT="${PORT:-8080}"
cd /MoneyPrinterTurbo

python -m app.server_boot || exit 1

pids=()
python -m app.farm_hub & pids+=($!)
streamlit run ./webui/Main.py --server.address=127.0.0.1 --server.port=8501 --server.headless=true \
    --browser.gatherUsageStats=False --client.toolbarMode=minimal --logger.hideWelcomeMessage=True \
    --server.showEmailPrompt=False & pids+=($!)
envsubst '${PORT}' < docker/nginx.conf.template > /tmp/nginx.conf
nginx -c /tmp/nginx.conf -g 'daemon off;' & pids+=($!)

trap 'kill "${pids[@]}" 2>/dev/null; exit 0' TERM INT
wait -n
echo "[start] one of the processes stopped: restarting the container" >&2
kill "${pids[@]}" 2>/dev/null
exit 1
