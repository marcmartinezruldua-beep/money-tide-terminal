#!/bin/bash
pkill -f "tide_terminal.py --web" && echo "Money Tide stopped." || echo "Money Tide was not running."
sleep 2
