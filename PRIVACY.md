# Privacy

Droplock runs on your machine and collects nothing. There is no telemetry, no account and no
service behind it: the plugin's scripts and hook make no network requests and never connect to
a database.

## What it reads

- The migration files you point the review at.
- In Claude Code and Cowork, the migrate gate reads the command Claude is about to run, the
  review record `.droplock/review`, and the migration files the record lists, to hash them.

## What it writes

`.droplock/review` and `.droplock/.gitignore` in your project root. The record holds migration
file names and their SHA-256 hashes, the verdict, finding counts, a timestamp and, when you
approve a BLOCK verdict, the reason you gave. It does not hold migration contents. Delete the
`.droplock` folder to forget the review.

## What leaves your machine

Nothing, from the plugin. In chat on claude.ai, files you attach are processed by Claude inside
your conversation under Anthropic's own privacy policy.

## Contact

Questions or concerns: https://github.com/njrkay/droplock/issues
