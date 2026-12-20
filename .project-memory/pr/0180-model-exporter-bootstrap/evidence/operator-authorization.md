# Operator sequencing authorization — PR0180 / MLOPS-BOOTSTRAP-01

Date: 2026-12-20 (Europe/London; chat reply).

Question presented to the operator:

> Фиксируем операторское разрешение на PR0180 сразу после текущего OPS-CD-01, перед OBS-02, только для разработки и staging-пилота (без разрешения production activation или merge)?

Operator response (verbatim):

> Да, разрешаю это исключение из ROADMAP

Authorized: narrow exception to ROADMAP to develop PR0180 and prepare the synthetic staging pilot after current OPS-CD-01 and before OBS-02. This does not waive pending OBS/CD/IR gates. The operator had already created the IAM roles, GitHub environments, variables and feature branch before this recorded decision.

Not authorized by this response: merge, production activation, deployment timer changes, live IAM policy/trust changes, upload or execution of real model/patient data, registry changes or autonomous production promotion. Separate review/authorization is required for the operational changes listed in PLAN.md. Independent delta plan review is required before coding.

Evidence: explicit operator reply in this conversation; this document transcribes that reply and is not an independent signature or an execution receipt.
