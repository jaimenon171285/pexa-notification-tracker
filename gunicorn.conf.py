# gunicorn reads this file by itself (./gunicorn.conf.py), whatever the start command says.
#
# One request may take up to 120 s before its worker is killed (the default is 30 s).
# A note from Apollo reads every weekly tab, and by December 2026 the workbook had grown
# enough (a 107-matter week) that these reads passed 30 s: the worker was killed mid-call,
# Apollo got a 502, and a note could be left with its words in the cell and no colour
# (Jai, 10 Dec 2026 — the grey "SD lodged" cells). Render's logs showed WORKER TIMEOUT
# on each one.
timeout = 120

# Four threads in the one worker (11 Dec 2026). A sheet note holds a request for about a minute, and with one
# thread everything else waited behind it: /api/stats took 40-90 s, so the uptime monitor called the tracker down
# and Apollo's morning sheet check timed out. Threads let the quick pages answer while a note is being written.
worker_class = "gthread"
threads = 4
