# Bremen Model Exporter — локальный пилот PR0180

Из корня Bremen:
```bash
cd tools/model_exporter
WORK="$(mktemp -d)"
python3 -m bremen_exporter --help
python3 -m bremen_exporter doctor examples/scientific-project
python3 -m bremen_exporter pack examples/scientific-project "$WORK/scientific-package.zip"
python3 -m bremen_exporter verify "$WORK/scientific-package.zip"
python3 -m bremen_exporter unpack "$WORK/scientific-package.zip" "$WORK/restored"
```

Для установленной команды используйте отдельный venv и `python -m pip install .`.
Команды выше работают без AWS и без BREMEN_USER/BREMEN_PASS. Это синтетическая модель, без медицинских данных. Ошибки импортов обнаруживает отдельная Linux-сборка и golden smoke, а не doctor.

Для Славы: сохранить свой пакет Python с исходной структурой импортов, перечислить модели, конфиги, зависимости и golden tests в descriptor. Пока разрешена только офлайн-подготовка. Реальные архивы, выдача credentials, загрузка и регистрация — отдельное согласование.

Три GitHub workflow: CI без AWS, ручной OIDC probe/синтетический submit с main и вызываемый read-only intake. Не запускайте live workflow до прохождения операторских gates в AWS_SETUP.md. ZIP ≠ immutable release: канонический builder, worker contract, ReleaseCache и canary остаются этапом C.
