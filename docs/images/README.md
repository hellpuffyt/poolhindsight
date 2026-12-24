# How the pictures were made

`tools/screenshots.py` runs the commands below and draws what they printed. Nothing is edited.

```sh
pip install . pillow==12.0.0
python tools/screenshots.py
```

It needs macOS, because it uses the system font Menlo.

| Picture | Command |
|---|---|
| `report-*.png` | `poolhindsight examples/checkout.csv` |
| `refusal-*.png` | `poolhindsight tests/logs/slow-only-overlap.csv; echo exit code $?` |
| `social-preview.png` | the pool table of `poolhindsight examples/checkout.csv` |
