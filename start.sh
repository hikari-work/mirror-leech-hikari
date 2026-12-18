ulimit -n 65536

source mltbenv/bin/activate
python3 update.py
python3 -m bot
