#!/bin/sh
set -e
export DATA_DIR=/data
cd /app
# First start only: bring the settings and history across from an earlier copy of this app, if it left them for us
python3 transfer.py import || echo "transfer: the import did not finish; the files were left in place"
exec python3 -c "import app; app.start_background(); app.app.run(host='0.0.0.0', port=8099)"
