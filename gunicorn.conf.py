# gunicorn reads this file by itself (./gunicorn.conf.py), whatever the start command says.
#
# One request may take up to 120 s before its worker is killed (the default is 30 s).
# A note from Apollo reads every weekly tab, and by December 2026 the workbook had grown
# enough (a 107-matter week) that these reads passed 30 s: the worker was killed mid-call,
# Apollo got a 502, and a note could be left with its words in the cell and no colour
# (Jai, 10 Dec 2026 — the grey "SD lodged" cells). Render's logs showed WORKER TIMEOUT
# on each one.
timeout = 120
