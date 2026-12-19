#!/bin/bash
# Start the kyProjects server

cd "$(dirname "$0")"

echo "🔄 Regenerating dashboard..."
python3 generate_dashboard.py

echo ""
echo "🚀 Starting server..."
python3 server.py
