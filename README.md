# Size Guide Scraper (Case Study)

Small Python scraper that extracts:
- **Products** (title, URL, available sizes when detectable)
- **Size guides** (tables/text/PDF tables when available)

Outputs are written as JSON files in `./output/`.

## Requirements

- Python 3
- Install dependencies:

```bash
python -m pip install -r requirements.txt
```

## Run

Run the default configured sites:

```bash
python script.py
```

Run a single site (alias or URL):

```bash

python script.py https://kleman-france.com
```

Results:
- `output/products_<site>.json`
- `output/size_guide_<site>.json`
