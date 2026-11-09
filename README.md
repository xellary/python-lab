# school-lab (ЛР 1 — Python Core)

Основа системы онлайн-школы для приёма, валидации и анализа учебных сдач.

- **Траектория:** Python Core
- **Уровень:** Основной (этап А — приём и валидация)

## Установка и запуск

```powershell
python -m pip install --no-build-isolation --no-deps .
school-lab import data/submissions.jsonl
python -m unittest discover -s tests -v
```
