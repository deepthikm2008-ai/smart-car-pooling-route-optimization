
import json
import math
import sqlite3
import time
from datetime import datetime
from pathlib import Path

import folium
import pandas as pd
import requests
import streamlit as st
from geopy.geocoders import Nominatim
from streamlit_folium import st_folium

try:
    from ortools.constraint_solver import pywrapcp, routing_enums_pb2
    ORTOOLS_AVAILABLE = True
except ImportError:
    ORTOOLS_AVAILABLE = False

APP_DIR = Path(__file__).resolve().parent
DB_PATH = APP_DIR / "transport_history.sqlite3"
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
OSRM_BASE = "https://router.project-osrm.org"

st.set_page_config(page_title="Smart Transport Optimization System", page_icon="🚌", layout="wide")
st.title("Smart Transport Optimization System")
st.caption("A generalized people, driver, vehicle, shift and route optimization platform.")

st.info(
    "Mapping and routing use OpenStreetMap-based services (Nominatim and the public OSRM demo server). "
    "They are best-effort public services, not a production SLA. For real deployments, use approved/self-hosted "
    "services, obtain consent for personal data, and protect driver and passenger information."
)

# ---------------------------- Data templates ----------------------------
PEOPLE_COLUMNS = [
    "Person_ID", "Person_Name", "Phone_Number", "Emergency_Contact",
    "Pickup_Address", "Pickup_PIN_Code", "Pickup_Latitude", "Pickup_Longitude",
    "Dropoff_Address", "Dropoff_PIN_Code", "Dropoff_Latitude", "Dropoff_Longitude",
    "Shift_ID", "Trip_Type"
]
DRIVER_COLUMNS = [
    "Driver_ID", "Driver_Name", "Phone_Number", "Company_Name",
    "License_Number", "Photo_File", "Vehicle_ID", "Availability"
]
VEHICLE_COLUMNS = [
    "Vehicle_ID", "Vehicle_Number", "Vehicle_Type", "Seating_Capacity",
    "Driver_ID", "Start_Address", "Start_PIN_Code", "Start_Latitude",
    "Start_Longitude", "Availability"
]

def make_template(columns):
    return pd.DataFrame(columns=columns)

def db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS allocations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            shift_id TEXT NOT NULL,
            organization_name TEXT NOT NULL,
            organization_address TEXT NOT NULL,
            trip_type TEXT NOT NULL,
            payload TEXT NOT NULL
        )
    """)
    conn.commit()
    return conn

def save_allocation(shift_id, org_name, org_address, trip_type, payload):
    with db() as conn:
        conn.execute(
            "INSERT INTO allocations(created_at, shift_id, organization_name, organization_address, trip_type, payload) VALUES (?, ?, ?, ?, ?, ?)",
            (datetime.now().isoformat(timespec="seconds"), shift_id, org_name, org_address, trip_type, json.dumps(payload))
        )

def load_history():
    with db() as conn:
        return pd.read_sql_query(
            "SELECT id, created_at, shift_id, organization_name, organization_address, trip_type FROM allocations ORDER BY id DESC",
            conn
        )

def clean_text(value):
    if pd.isna(value):
        return ""
    return str(value).strip()

def geocode_address(address, pincode, country="India"):
    query = ", ".join(x for x in [clean_text(address), clean_text(pincode), country] if x)
    if not query:
        raise ValueError("Address and PIN code are both empty.")
    response = requests.get(
        NOMINATIM_URL,
        params={"q": query, "format": "jsonv2", "limit": 1, "addressdetails": 1},
        headers={"User-Agent": "SmartTransportOptimizationSystem/1.0 (educational project)"},
        timeout=25
    )
    response.raise_for_status()
    results = response.json()
    if not results:
        raise ValueError(f"Could not locate: {query}")
    return float(results[0]["lat"]), float(results[0]["lon"])

def ensure_coordinates(df, address_col, pin_col, lat_col, lon_col):
    df = df.copy()
    for col in [lat_col, lon_col]:
        if col not in df.columns:
            df[col] = None
    unresolved = []
    for idx, row in df.iterrows():
        lat, lon = row.get(lat_col), row.get(lon_col)
        valid = pd.notna(lat) and pd.notna(lon)
        if valid:
            try:
                float(lat); float(lon)
                continue
            except (TypeError, ValueError):
                pass
        unresolved.append(idx)

    progress = st.progress(0, text="Finding coordinates for addresses...")
    errors = []
    for n, idx in enumerate(unresolved):
        row = df.loc[idx]
        try:
            lat, lon = geocode_address(row.get(address_col, ""), row.get(pin_col, ""))
            df.at[idx, lat_col] = lat
            df.at[idx, lon_col] = lon
            time.sleep(1.05)  # Respect public Nominatim usage rate.
        except Exception as exc:
            errors.append(f"Row {idx + 2}: {exc}")
        progress.progress((n + 1) / max(1, len(unresolved)), text=f"Geocoded {n + 1}/{len(unresolved)}")
    progress.empty()
    if errors:
        st.warning("Some addresses could not be geocoded:\n\n" + "\n".join(errors[:12]))
    return df

def haversine_km(a, b):
    r = 6371.0
    lat1, lon1 = map(math.radians, a)
    lat2, lon2 = map(math.radians, b)
    dlat, dlon = lat2 - lat1, lon2 - lon1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))

def osrm_table(coords):
    # OSRM expects longitude,latitude pairs. Keep a reasonable public-demo request size.
    if len(coords) > 90:
        raise ValueError("This starter app limits one routing matrix to 90 coordinates. Split large shifts into smaller groups or use a self-hosted OSRM service.")
    coord_text = ";".join(f"{lon},{lat}" for lat, lon in coords)
    url = f"{OSRM_BASE}/table/v1/driving/{coord_text}"
    response = requests.get(url, params={"annotations": "distance,duration"}, timeout=60)
    response.raise_for_status()
    data = response.json()
    if data.get("code") != "Ok":
        raise RuntimeError(data.get("message", "OSRM table request failed"))
    # OSRM returns meters and seconds; convert distance to integer metres for OR-Tools.
    return data["distances"], data["durations"]

def osrm_route(coords):
    if len(coords) < 2:
        return []
    coord_text = ";".join(f"{lon},{lat}" for lat, lon in coords)
    url = f"{OSRM_BASE}/route/v1/driving/{coord_text}"
    response = requests.get(
        url,
        params={"overview": "full", "geometries": "geojson", "steps": "false"},
        timeout=60
    )
    response.raise_for_status()
    data = response.json()
    if data.get("code") != "Ok" or not data.get("routes"):
        raise RuntimeError(data.get("message", "OSRM route request failed"))
    return [[lat, lon] for lon, lat in data["routes"][0]["geometry"]["coordinates"]]

def nearest_neighbor_route(distance_matrix, start_index, remaining):
    route = []
    current = start_index
    remaining = set(remaining)
    while remaining:
        nxt = min(remaining, key=lambda i: distance_matrix[current][i] if distance_matrix[current][i] is not None else 10**12)
        route.append(nxt)
        remaining.remove(nxt)
        current = nxt
    return route

def optimize_one_vehicle(distance_matrix, start_index, end_index, stop_indices):
    # OR-Tools solves the stop order for one vehicle. Fallback is nearest-neighbour.
    if not stop_indices:
        return []
    if not ORTOOLS_AVAILABLE:
        return nearest_neighbor_route(distance_matrix, start_index, stop_indices)
    manager = pywrapcp.RoutingIndexManager(len(distance_matrix), 1, [start_index], [end_index])
    routing = pywrapcp.RoutingModel(manager)
    def distance_callback(from_index, to_index):
        a = manager.IndexToNode(from_index)
        b = manager.IndexToNode(to_index)
        value = distance_matrix[a][b]
        return int(value if value is not None else 10**9)
    transit = routing.RegisterTransitCallback(distance_callback)
    routing.SetArcCostEvaluatorOfAllVehicles(transit)
    params = pywrapcp.DefaultRoutingSearchParameters()
    params.first_solution_strategy = routing_enums_pb2.FirstSolutionStrategy.PATH_CHEAPEST_ARC
    params.local_search_metaheuristic = routing_enums_pb2.LocalSearchMetaheuristic.GUIDED_LOCAL_SEARCH
    params.time_limit.seconds = 3
    solution = routing.SolveWithParameters(params)
    if solution is None:
        return nearest_neighbor_route(distance_matrix, start_index, stop_indices)
    index = routing.Start(0)
    ordered = []
    while not routing.IsEnd(index):
        node = manager.IndexToNode(index)
        if node in stop_indices:
            ordered.append(node)
        index = solution.Value(routing.NextVar(index))
    return ordered

def split_people_by_capacity(people, vehicles, trip_type):
    # Capacity-aware allocation. PIN code is used as a first-pass geographic grouping key.
    available = vehicles.copy()
    available["Seating_Capacity"] = pd.to_numeric(available["Seating_Capacity"], errors="coerce")
    available = available[
        (available["Availability"].astype(str).str.lower().isin(["available", "yes", "true", "1", ""]))
        & (available["Seating_Capacity"] > 0)
    ].sort_values("Seating_Capacity", ascending=False)
    if available.empty:
        raise ValueError("No available vehicles with a valid seating capacity.")

    people = people.copy()
    address_prefix = "Pickup" if trip_type == "Pickup" else "Dropoff"
    people["_pin"] = people.get(f"{address_prefix}_PIN_Code", "").fillna("").astype(str).str.strip()
    people["_lat"] = pd.to_numeric(people.get(f"{address_prefix}_Latitude"), errors="coerce")
    people["_lon"] = pd.to_numeric(people.get(f"{address_prefix}_Longitude"), errors="coerce")
    people = people.sort_values(["_pin", "_lat", "_lon"], na_position="last")

    assignments, cursor = [], 0
    for _, vehicle in available.iterrows():
        capacity = int(vehicle["Seating_Capacity"])
        group = people.iloc[cursor:cursor + capacity].copy()
        if group.empty:
            break
        assignments.append((vehicle, group))
        cursor += len(group)
    if cursor < len(people):
        raise ValueError(
            f"Insufficient vehicle capacity: {len(people) - cursor} people remain unassigned. "
            "Upload more available vehicles or adjust capacities."
        )
    return assignments

def build_routes(people, drivers, vehicles, org_lat, org_lon, trip_type):
    assignments = split_people_by_capacity(people, vehicles, trip_type)
    output, map_data = [], []
    for vehicle, group in assignments:
        vehicle_id = clean_text(vehicle["Vehicle_ID"])
        driver_id = clean_text(vehicle.get("Driver_ID", ""))
        driver_rows = drivers[drivers["Driver_ID"].astype(str) == driver_id] if driver_id else pd.DataFrame()
        driver = driver_rows.iloc[0] if not driver_rows.empty else None

        if trip_type == "Pickup":
            address_col, lat_col, lon_col = "Pickup_Address", "Pickup_Latitude", "Pickup_Longitude"
            # Pickup route: vehicle starts at its base (or organization) and collects people, ending at organization.
            start_lat = pd.to_numeric(pd.Series([vehicle.get("Start_Latitude")]), errors="coerce").iloc[0]
            start_lon = pd.to_numeric(pd.Series([vehicle.get("Start_Longitude")]), errors="coerce").iloc[0]
            if pd.isna(start_lat) or pd.isna(start_lon):
                start_lat, start_lon = org_lat, org_lon
            start = (float(start_lat), float(start_lon))
            end = (org_lat, org_lon)
        else:
            address_col, lat_col, lon_col = "Dropoff_Address", "Dropoff_Latitude", "Dropoff_Longitude"
            # Drop route: organization -> passenger destinations -> organization (closed operational loop).
            start = (org_lat, org_lon)
            end = (org_lat, org_lon)

        stops = []
        for _, person in group.iterrows():
            stops.append({
                "id": clean_text(person["Person_ID"]),
                "name": clean_text(person.get("Person_Name", "")),
                "address": clean_text(person.get(address_col, "")),
                "lat": float(person[lat_col]),
                "lon": float(person[lon_col])
            })
        coords = [start] + [(s["lat"], s["lon"]) for s in stops] + [end]
        distances, durations = osrm_table(coords)
        # Convert null/unreachable road distances to a large penalty.
        matrix = [[int(v) if v is not None else 10**9 for v in row] for row in distances]
        stop_nodes = list(range(1, len(stops) + 1))
        ordered_nodes = optimize_one_vehicle(matrix, 0, len(coords) - 1, stop_nodes)
        ordered_stops = [stops[i - 1] for i in ordered_nodes]
        ordered_coords = [start] + [(s["lat"], s["lon"]) for s in ordered_stops] + [end]
        try:
            road_line = osrm_route(ordered_coords)
        except Exception:
            road_line = ordered_coords

        total_m = 0
        total_s = 0
        node_order = [0] + ordered_nodes + [len(coords) - 1]
        for a, b in zip(node_order, node_order[1:]):
            d, t = distances[a][b], durations[a][b]
            if d is not None: total_m += d
            if t is not None: total_s += t

        output.append({
            "Vehicle_ID": vehicle_id,
            "Vehicle_Number": clean_text(vehicle.get("Vehicle_Number", "")),
            "Vehicle_Type": clean_text(vehicle.get("Vehicle_Type", "")),
            "Capacity": int(vehicle["Seating_Capacity"]),
            "People_Count": len(ordered_stops),
            "Driver_ID": driver_id,
            "Driver_Name": clean_text(driver["Driver_Name"]) if driver is not None else "",
            "Driver_Phone": clean_text(driver["Phone_Number"]) if driver is not None else "",
            "Company_Name": clean_text(driver["Company_Name"]) if driver is not None else clean_text(vehicle.get("Company_Name", "")),
            "Distance_km": round(total_m / 1000, 2),
            "Estimated_Duration_min": round(total_s / 60, 1),
            "Stop_Order": " → ".join(s["id"] for s in ordered_stops),
            "Stops": ordered_stops
        })
        map_data.append({"vehicle": vehicle_id, "line": road_line, "stops": ordered_stops, "start": start, "end": end})
    return output, map_data

def validate_columns(df, required, label):
    missing = [c for c in required if c not in df.columns]
    if missing:
        raise ValueError(f"{label} workbook is missing columns: {', '.join(missing)}")

def download_template(label, columns):
    st.download_button(
        f"Download {label} template",
        make_template(columns).to_csv(index=False).encode("utf-8-sig"),
        file_name=f"{label.lower().replace(' ', '_')}_template.csv",
        mime="text/csv"
    )

# ---------------------------- Sidebar: organization ----------------------------
st.sidebar.header("Organization / destination")
org_name = st.sidebar.text_input("Organization name", "My Organization")
org_type = st.sidebar.selectbox("Organization type", ["Company", "School", "Other"])
org_address = st.sidebar.text_input("Organization address")
org_pin = st.sidebar.text_input("Organization PIN code")
country = st.sidebar.text_input("Country", "India")
org_lat_input = st.sidebar.text_input("Organization latitude (optional)")
org_lon_input = st.sidebar.text_input("Organization longitude (optional)")

st.sidebar.header("Shift")
shift_id = st.sidebar.text_input("Shift ID", "SHIFT_01")
shift_time = st.sidebar.time_input("Shift start time")
trip_type = st.sidebar.selectbox("Trip direction", ["Pickup", "Drop"])
st.sidebar.caption("Pickup: vehicles collect people and take them to the organization. Drop: vehicles take people from the organization to their destinations.")

st.sidebar.header("Data templates")
download_template("People", PEOPLE_COLUMNS)
download_template("Drivers", DRIVER_COLUMNS)
download_template("Vehicles", VEHICLE_COLUMNS)

st.header("1. Upload the three workbooks")
c1, c2, c3 = st.columns(3)
with c1:
    people_file = st.file_uploader("People details (.xlsx)", type=["xlsx"], key="people")
with c2:
    drivers_file = st.file_uploader("Driver details (.xlsx)", type=["xlsx"], key="drivers")
with c3:
    vehicles_file = st.file_uploader("Vehicle details (.xlsx)", type=["xlsx"], key="vehicles")

if people_file and drivers_file and vehicles_file:
    try:
        people = pd.read_excel(people_file)
        drivers = pd.read_excel(drivers_file)
        vehicles = pd.read_excel(vehicles_file)
        validate_columns(people, ["Person_ID", "Person_Name", "Pickup_Address", "Pickup_PIN_Code", "Dropoff_Address", "Dropoff_PIN_Code", "Shift_ID", "Trip_Type"], "People")
        validate_columns(drivers, ["Driver_ID", "Driver_Name", "Phone_Number", "Vehicle_ID", "Availability"], "Drivers")
        validate_columns(vehicles, ["Vehicle_ID", "Vehicle_Number", "Vehicle_Type", "Seating_Capacity", "Driver_ID", "Availability"], "Vehicles")

        st.success(f"Loaded {len(people)} people, {len(drivers)} drivers and {len(vehicles)} vehicles.")
        st.subheader("2. Minimum vehicle requirement")
        selected_people = people[people["Shift_ID"].astype(str) == shift_id]
        if "Trip_Type" in selected_people.columns:
            selected_people = selected_people[selected_people["Trip_Type"].astype(str).str.lower().isin([trip_type.lower(), "both"])]
        selected_vehicles = vehicles[vehicles["Availability"].astype(str).str.lower().isin(["available", "yes", "true", "1", ""])]
        capacities = pd.to_numeric(selected_vehicles["Seating_Capacity"], errors="coerce").dropna()
        capacities = sorted([int(x) for x in capacities if x > 0], reverse=True)
        count = len(selected_people)
        total_capacity = sum(capacities)
        st.metric("People in selected shift", count)
        st.metric("Available passenger seats", total_capacity)
        # Calculate a practical minimum count assuming the largest available capacity can be repeated.
        max_capacity = max(capacities) if capacities else 0
        minimum = math.ceil(count / max_capacity) if max_capacity else 0
        st.metric("Theoretical minimum vehicles (largest capacity)", minimum)
        st.caption("Theoretical minimum assumes enough vehicles of the largest available capacity. Actual allocation uses the uploaded vehicle inventory and each vehicle's capacity.")

        st.subheader("3. Prepare locations")
        if st.button("Geocode missing coordinates and optimize routes", type="primary"):
            if not org_address and not (org_lat_input and org_lon_input):
                st.error("Enter the organization address or provide both organization coordinates.")
                st.stop()
            try:
                if org_lat_input.strip() and org_lon_input.strip():
                    org_lat, org_lon = float(org_lat_input), float(org_lon_input)
                else:
                    org_lat, org_lon = geocode_address(org_address, org_pin, country)
                st.write(f"Organization coordinates: {org_lat:.6f}, {org_lon:.6f}")

                if selected_people.empty:
                    st.error("No people match this shift and trip direction.")
                    st.stop()

                if trip_type == "Pickup":
                    people_geo = ensure_coordinates(selected_people, "Pickup_Address", "Pickup_PIN_Code", "Pickup_Latitude", "Pickup_Longitude")
                else:
                    people_geo = ensure_coordinates(selected_people, "Dropoff_Address", "Dropoff_PIN_Code", "Dropoff_Latitude", "Dropoff_Longitude")

                lat_col = "Pickup_Latitude" if trip_type == "Pickup" else "Dropoff_Latitude"
                lon_col = "Pickup_Longitude" if trip_type == "Pickup" else "Dropoff_Longitude"
                people_geo[lat_col] = pd.to_numeric(people_geo[lat_col], errors="coerce")
                people_geo[lon_col] = pd.to_numeric(people_geo[lon_col], errors="coerce")
                people_geo = people_geo.dropna(subset=[lat_col, lon_col])
                if people_geo.empty:
                    st.error("No usable coordinates were found. Check addresses/PIN codes or fill latitude and longitude columns.")
                    st.stop()

                routes, map_data = build_routes(people_geo, drivers, selected_vehicles, org_lat, org_lon, trip_type)
                route_df = pd.DataFrame([{k: v for k, v in r.items() if k != "Stops"} for r in routes])
                st.session_state["last_routes"] = routes
                st.session_state["last_map_data"] = map_data
                st.session_state["last_route_df"] = route_df
                st.session_state["last_org"] = {"lat": org_lat, "lon": org_lon}
                st.session_state["last_shift"] = shift_id
                st.session_state["last_trip"] = trip_type
                payload = {
                    "routes": routes,
                    "organization": {"name": org_name, "type": org_type, "address": org_address, "pin": org_pin, "lat": org_lat, "lon": org_lon},
                    "shift_time": str(shift_time)
                }
                save_allocation(shift_id, org_name, org_address, trip_type, payload)
                st.success("Allocation completed and saved to local shift history.")
            except Exception as exc:
                st.error(f"Could not complete allocation: {exc}")

    except Exception as exc:
        st.error(f"Workbook validation error: {exc}")


def _excel_bytes(frame):
    from io import BytesIO
    output = BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        frame.to_excel(writer, index=False, sheet_name="Allocation")
    return output.getvalue()

# ---------------------------- Results ----------------------------
if "last_routes" in st.session_state:
    st.header("4. Allocation results")
    routes = st.session_state["last_routes"]
    route_df = st.session_state["last_route_df"]
    st.dataframe(route_df, use_container_width=True, hide_index=True)
    st.download_button(
        "Download this shift allocation (Excel)",
        data=route_df.to_excel if False else _excel_bytes(route_df),
        file_name=f"{st.session_state.get('last_shift', 'shift')}_allocation.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    st.subheader("Vehicle route map")
    map_data = st.session_state["last_map_data"]
    org = st.session_state["last_org"]
    fmap = folium.Map(location=[org["lat"], org["lon"]], zoom_start=11, control_scale=True)
    folium.Marker([org["lat"], org["lon"]], tooltip="Organization", popup="Organization", icon=folium.Icon(color="red", icon="home")).add_to(fmap)
    palette = ["blue", "green", "purple", "orange", "darkred", "cadetblue", "darkgreen", "pink"]
    for i, item in enumerate(map_data):
        color = palette[i % len(palette)]
        if item["line"]:
            folium.PolyLine(item["line"], color=color, weight=4, opacity=0.8, tooltip=f"Vehicle {item['vehicle']}").add_to(fmap)
        for n, stop in enumerate(item["stops"], start=1):
            folium.Marker(
                [stop["lat"], stop["lon"]],
                tooltip=f"{item['vehicle']} - Stop {n}: {stop['name']}",
                popup=f"{stop['id']} | {stop['name']}<br>{stop['address']}",
                icon=folium.Icon(color=color, icon="user")
            ).add_to(fmap)
    st_folium(fmap, use_container_width=True, height=560)

    st.subheader("Vehicle-wise stop details")
    for route in routes:
        with st.expander(f"{route['Vehicle_ID']} — {route['People_Count']} people"):
            st.write({
                "Driver": route["Driver_Name"],
                "Driver phone": route["Driver_Phone"],
                "Vehicle": route["Vehicle_Number"],
                "Distance (km)": route["Distance_km"],
                "Estimated duration (min)": route["Estimated_Duration_min"]
            })
            st.dataframe(pd.DataFrame(route["Stops"]), use_container_width=True, hide_index=True)

st.header("5. Saved shift history")
history = load_history()
if history.empty:
    st.caption("No saved allocations yet. Completed shifts will appear here.")
else:
    st.dataframe(history, use_container_width=True, hide_index=True)
    selected_id = st.selectbox("View saved allocation ID", history["id"].tolist())
    if st.button("Load saved allocation"):
        with db() as conn:
            row = conn.execute("SELECT payload FROM allocations WHERE id = ?", (int(selected_id),)).fetchone()
        if row:
            payload = json.loads(row[0])
            st.json(payload)

st.caption("Starter implementation: route allocation is capacity-aware and PIN-code-first, with road-distance stop ordering. Review and test with non-sensitive sample data before operational use.")
