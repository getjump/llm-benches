CREATE TABLE hits (
  day TEXT NOT NULL,
  path TEXT NOT NULL,
  client TEXT NOT NULL,
  n INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (day, path, client)
);

CREATE TABLE views (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  day TEXT NOT NULL,
  path TEXT NOT NULL,
  ref_host TEXT,
  country TEXT,
  entry INTEGER NOT NULL DEFAULT 0,
  vid TEXT
);
CREATE INDEX views_day ON views (day);

CREATE TABLE salts (
  day TEXT PRIMARY KEY,
  salt TEXT NOT NULL
);

CREATE TABLE counters (
  day TEXT NOT NULL,
  kind TEXT NOT NULL,
  n INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (day, kind)
);
