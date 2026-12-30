# Smart Transport Optimization System (starter)

## Run on Windows PowerShell

```powershell
cd "$HOME\Downloads\smart_transport_optimization_system"
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python -m streamlit run app.py
```

Open the local URL shown by Streamlit (usually http://localhost:8501).

## Three Excel workbooks

- `people_template.xlsx`
- `drivers_template.xlsx`
- `vehicles_template.xlsx`

## Notes and limitations

- Organization details and shift are entered in the sidebar.
- People workbook supports separate pickup and drop-off addresses and optional coordinates.
- Missing coordinates are looked up through OpenStreetMap Nominatim. Public Nominatim is rate-limited; geocoding many rows can take time.
- Road distances, durations and route geometries are requested from the public OSRM demo server. This is not guaranteed for production use.
- People are first sorted by PIN code and coordinates, then placed into available vehicles in descending capacity order. OR-Tools optimizes stop order within each vehicle. This is a starter allocation heuristic, not a globally optimal multi-vehicle assignment solver.
- Public routing services may limit large matrices. This starter limits one vehicle matrix to 90 coordinates.
- Completed allocations are saved locally in `transport_history.sqlite3`.
- Use synthetic/sample data while testing. Do not upload children's or employees' personal data to public services without consent and an approved privacy review.
- Driver photo filenames are stored in the driver workbook. Keep the image files in the project folder; photo display can be added as a next enhancement.
