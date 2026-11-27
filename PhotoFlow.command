#!/bin/bash
# Double-click to start PhotoFlow
cd "$(dirname "$0")"
exec /usr/bin/env python3 photoflow.py
