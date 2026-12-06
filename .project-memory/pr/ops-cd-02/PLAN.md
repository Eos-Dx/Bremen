# OPS-CD-02 plan

Operator approved final operational closure after two managed production deployments, synthetic H5 runs, Teams delivery, and measured peak 1076 MiB of 1664 MiB (zero OOM). Scope: bounded host image retention; isolated rollback acceptance; private dedicated Cloudflare Tunnel hostname; one-time operator-controlled activation after evidence. No changes to controller transaction implementation, scientific model logic or existing production TLS route. No new model self-service code; roadmap only.

Acceptance: exact main CI, retention policy unit tests, isolated real Docker/TLS rollback and interrupted recovery on host, reviewed dry-run/actual retention, public Access denial and authorized browser verification, resource gate and confirmed cache exclusivity/maintenance policy, auto timer observed active. No intentional production failure. New host code installed only from verified merged bytes. No claim of independent review or live acceptance until observed.
