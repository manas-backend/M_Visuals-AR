#!/usr/bin/env bash
# Mahalliy ishga tushirish: ./run.sh  ->  http://localhost:8000/admin
cd "$(dirname "$0")"
[ -f .env ] || cp .env.example .env
exec python3 -m uvicorn backend.main:app --host 0.0.0.0 --port 8000
