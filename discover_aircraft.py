import os
import time
import math
import json
import datetime
import requests

REPO_DIR = os.path.expanduser("~/Skydiving-Skytrack")
DROPZONES_FILE = os.path.join(REPO_DIR, "dropzones.json")
FLEET_FILE = os.path.join(REPO_DIR, "fleet.json")

OUT_TXT = os.path.expanduser("~/discovered_aircraft.txt")
OUT_JSON = os.path.expanduser("~/discovered_aircraft.json")

HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Referer": "https://www.flightradar24.com/",
    "Origin": "https://www.flightradar24.com"
}

def haversine_m(lat1, lon1, lat2, lon2):
    R = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R * math.atan2(math.sqrt(a), math.sqrt(1 - a))

def load_configs():
    with open(DROPZONES_FILE, "r") as f:
        dzs = json.load(f)
    with open(FLEET_FILE, "r") as f:
        fleet = json.load(f)
    known_regs = {k.strip().upper() for k in fleet.keys()}
    known_hexes = {v.get("hex", "").strip().upper() for v in fleet.values() if v.get("hex")}
    return dzs, known_regs, known_hexes

def load_discovered():
    if os.path.exists(OUT_JSON):
        try:
            with open(OUT_JSON, "r") as f:
                return json.load(f)
        except Exception:
            pass
    return {}

def save_discovered(discovered):
    with open(OUT_JSON, "w") as f:
        json.dump(discovered, f, indent=2)

    lines = [
        "==========================================================",
        "  SKYTRACK DISCOVERY - NUOVI VELIVOLI RILEVATI SULLE DZ",
        f"  Ultimo aggiornamento: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "==========================================================\n"
    ]
    if not discovered:
        lines.append("Nessun nuovo velivolo rilevato finora.\n")
    else:
        for key, item in sorted(discovered.items(), key=lambda x: x[1]["last_seen"], reverse=True):
            reg = item["reg"] or "SCONOSCIUTA (Solo HEX/MLAT)"
            lines.append(f"🛩️  DROPZONE : {item['dz_name']} ({item['dz_id']})")
            lines.append(f"    Marche   : {reg}")
            lines.append(f"    ICAO HEX : {item['hex']}")
            lines.append(f"    Tipo ICAO: {item['aircraft_type'] or '--'} | Callsign: {item['callsign'] or '--'}")
            lines.append(f"    Quota Max: {item['max_alt_m']} m | Min Dist DZ: {item['min_dist_m']} m")
            lines.append(f"    Motivo   : {item['reason']}")
            lines.append(f"    Visto    : {item['first_seen']} -> {item['last_seen']} ({item['detections']} rilevamenti)")
            snippet_key = item["reg"] if item["reg"] else f"HEX-{item['hex']}"
            lines.append("    Snippet per fleet.json:")
            lines.append(f'      "{snippet_key}": {{"model": "{item["aircraft_type"] or "Aereo"}", "hex": "{item["hex"]}", "photo": ""}},')
            lines.append("-" * 58)

    with open(OUT_TXT, "w") as f:
        f.write("\n".join(lines) + "\n")


_disc_adsb_cache = []
_disc_adsb_last = 0
_disc_adsb_backoff = {}

def get_italy_adsb_snapshot():
    """Scarica l'intera Italia con 2 sole chiamate (raggio 250 NM) ogni 60s."""
    global _disc_adsb_cache, _disc_adsb_last, _disc_adsb_backoff
    now = time.time()
    if (now - _disc_adsb_last) < 60:
        return _disc_adsb_cache
    _disc_adsb_last = now

    centers = [
        (44.2, 10.8),  # Nord-Centro Italia (copre fino a ~Lazio/Toscana/Veneto/Piemonte)
        (40.2, 15.2),  # Centro-Sud Italia (copre Campania, Sicilia, Sardegna)
    ]
    providers = [
        ("adsb.fi", "https://opendata.adsb.fi/api/v2/lat/{lat}/lon/{lon}/dist/250"),
        ("adsb.lol", "https://api.adsb.lol/v2/lat/{lat}/lon/{lon}/dist/250"),
    ]

    merged = {}
    for name, url_tpl in providers:
        if now < _disc_adsb_backoff.get(name, 0):
            continue
        ok = True
        for clat, clon in centers:
            try:
                r = requests.get(url_tpl.format(lat=clat, lon=clon), headers={"User-Agent": "SkyTrackDiscovery/1.0"}, timeout=6)
                if r.status_code == 429:
                    _disc_adsb_backoff[name] = now + 180
                    print(f"⚠️ Discovery {name} 429: pausa 180s, passo al backup.")
                    ok = False
                    break
                if r.status_code == 200 and r.text.strip().startswith("{"):
                    for ac in r.json().get("ac", []):
                        h = str(ac.get("hex", "")).strip().upper()
                        if h and (ac.get("seen") or 0) <= 30:
                            merged[h] = ac
            except Exception:
                ok = False
                break
        if ok and merged:
            _disc_adsb_cache = list(merged.values())
            return _disc_adsb_cache
    return _disc_adsb_cache

def fetch_nearby_aircraft(c_lat, c_lon):
    targets = {}

    # 1. Flightradar24 (legge correttamente ICAO HEX da val[14])
    url_fr24 = (
        f"https://data-cloud.flightradar24.com/zones/fcgi/feed.js?"
        f"bounds={c_lat+0.15},{c_lat-0.15},{c_lon-0.15},{c_lon+0.15}"
        f"&faa=1&satellite=1&mlat=1&flarm=1&adsb=1&gnd=0&air=1&vehicles=0&estimated=1"
    )
    try:
        r = requests.get(url_fr24, headers=HEADERS, timeout=6)
        if r.status_code == 200:
            for k, val in r.json().items():
                if k in ["full_count", "version"] or not isinstance(val, list) or len(val) < 10:
                    continue
                hex_14 = str(val[14]).strip().upper() if len(val) > 14 and val[14] else ""
                hex_0 = str(val[0]).strip().upper() if len(val) > 0 and val[0] else ""
                raw_hex = hex_14 if len(hex_14) == 6 else hex_0
                raw_reg = str(val[9]).strip().upper() if len(val) > 9 and val[9] else ""
                uid = raw_reg if raw_reg else raw_hex
                if not uid:
                    continue
                targets[uid] = {
                    "lat": val[1],
                    "lon": val[2],
                    "alt_ft": val[4] or 0,
                    "speed_kt": val[5] or 0,
                    "type": str(val[8]).strip().upper() if len(val) > 8 and val[8] else "",
                    "reg": raw_reg,
                    "hex": raw_hex,
                    "vrt": val[15] or 0,
                    "callsign": str(val[16]).strip().upper() if len(val) > 16 and val[16] else ""
                }
    except Exception:
        pass

    # 2. Rete ADS-B non filtrata (cache globale: 2 chiamate ogni 60s + fallback adsb.fi -> adsb.lol)
    adsb_pool = get_italy_adsb_snapshot()
    for ac in adsb_pool:
        lat, lon = ac.get("lat"), ac.get("lon")
        alt_raw = ac.get("alt_baro")
        if lat is None or lon is None or alt_raw in [None, "ground"]:
            continue
        if haversine_m(lat, lon, c_lat, c_lon) > 6500:
            continue
        raw_hex = str(ac.get("hex", "")).strip().upper()
        raw_reg = str(ac.get("r", "")).strip().upper()
        uid = raw_reg if raw_reg else raw_hex
        if not uid:
            continue
        if uid not in targets:
            targets[uid] = {
                "lat": float(lat),
                "lon": float(lon),
                "alt_ft": float(alt_raw),
                "speed_kt": float(ac.get("gs") or 0),
                "type": str(ac.get("t", "")).strip().upper(),
                "reg": raw_reg,
                "hex": raw_hex,
                "vrt": float(ac.get("baro_rate") or ac.get("geom_rate") or 0),
                "callsign": str(ac.get("flight", "")).strip().upper()
            }
        else:
            if len(raw_hex) == 6:
                targets[uid]["hex"] = raw_hex
            if raw_reg and not targets[uid]["reg"]:
                targets[uid]["reg"] = raw_reg
            if ac.get("t") and not targets[uid]["type"]:
                targets[uid]["type"] = str(ac.get("t", "")).strip().upper()

    return targets

def main():
    dzs, known_regs, known_hexes = load_configs()
    discovered = load_discovered()
    save_discovered(discovered)

    candidates = {}

    print(f"🔎 Scanner avviato su {len(dzs)} dropzone (esclusi {len(known_regs)} aerei già in flotta).")
    print(f"📄 Risultati salvati in: {OUT_TXT}")

    while True:
        now = time.time()
        dt_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        for dz in dzs:
            dz_id = dz["id"]
            dz_name = dz["name"]
            c_lat, c_lon = dz["center_lat"], dz["center_lon"]

            targets = fetch_nearby_aircraft(c_lat, c_lon)
            for uid, t in targets.items():
                raw_hex = t["hex"]
                lat, lon = t["lat"], t["lon"]
                alt_ft = t["alt_ft"]
                speed_kt = t["speed_kt"]
                ac_type = t["type"]
                raw_reg = t["reg"]
                feed_vrt = t["vrt"]
                callsign = t["callsign"]

                if (raw_reg and raw_reg in known_regs) or (raw_hex and raw_hex in known_hexes):
                    continue

                alt_m = int(alt_ft * 0.3048)
                if alt_m < 1800 or alt_m > 5000:
                    continue

                dist_m = int(haversine_m(lat, lon, c_lat, c_lon))
                if dist_m > 5500:
                    continue

                ckey = (dz_id, uid)
                if ckey not in candidates or (now - candidates[ckey]["last_ts"]) > 900:
                    candidates[ckey] = {
                        "first_ts": now,
                        "last_ts": now,
                        "last_alt_ft": alt_ft,
                        "max_alt_m": alt_m,
                        "min_dist_m": dist_m,
                        "near_high_slow": False,
                        "dive_detected": False,
                        "reg": raw_reg,
                        "hex": raw_hex,
                        "type": ac_type,
                        "callsign": callsign
                    }
                else:
                    c = candidates[ckey]
                    dt = now - c["last_ts"]
                    derived_vs = ((alt_ft - c["last_alt_ft"]) / dt) * 60.0 if dt > 0 else 0
                    v_rate = min(feed_vrt, derived_vs) if abs(feed_vrt) >= 50 else derived_vs

                    c["last_ts"] = now
                    c["last_alt_ft"] = alt_ft
                    if alt_m > c["max_alt_m"]:
                        c["max_alt_m"] = alt_m
                    if dist_m < c["min_dist_m"]:
                        c["min_dist_m"] = dist_m
                    if raw_reg and not c["reg"]:
                        c["reg"] = raw_reg
                    if len(raw_hex) == 6:
                        c["hex"] = raw_hex
                    if ac_type and not c["type"]:
                        c["type"] = ac_type
                    if callsign and not c["callsign"]:
                        c["callsign"] = callsign

                    # 1. Passaggio lento in quota sopra la DZ (< 2.5 km, >= 2100m, <= 125 kt)
                    if dist_m <= 2500 and alt_m >= 2100 and speed_kt <= 125:
                        c["near_high_slow"] = True

                    # 2. Discesa/picchiata post-lancio adattata anche per C206/C207
                    is_piston_206 = ("206" in c["type"] or "207" in c["type"])
                    dive_vs_thresh = -850 if is_piston_206 else -1050
                    alt_drop_thresh = 250 if is_piston_206 else 320

                    if c["near_high_slow"] and (v_rate <= dive_vs_thresh or (c["max_alt_m"] - alt_m) >= alt_drop_thresh):
                        c["dive_detected"] = True

                    # Verifica conferma: (Lancio + Picchiata) oppure (Orbita > 3 min sopra 2100m entro 5km)
                    orbit_dur = now - c["first_ts"]
                    is_orbiting = (c["near_high_slow"] and orbit_dur >= 180 and speed_kt <= 125)

                    if c["dive_detected"] or is_orbiting:
                        reason = "Run-in + Picchiata" if c["dive_detected"] else f"Orbita in quota ({int(orbit_dur)}s)"
                        dkey = f"{dz_id}_{uid}"
                        is_new = dkey not in discovered

                        if is_new:
                            discovered[dkey] = {
                                "dz_id": dz_id,
                                "dz_name": dz_name,
                                "reg": c["reg"],
                                "hex": c["hex"],
                                "aircraft_type": c["type"],
                                "callsign": c["callsign"],
                                "max_alt_m": c["max_alt_m"],
                                "min_dist_m": c["min_dist_m"],
                                "reason": reason,
                                "first_seen": dt_str,
                                "last_seen": dt_str,
                                "detections": 1
                            }
                            print(f"🆕 [{dt_str}] NUOVO AEREO @ {dz_name}: Marche={c['reg'] or 'N/D'} | HEX={c['hex']} | Tipo={c['type']} | Quota={c['max_alt_m']}m ({reason})")
                        else:
                            entry = discovered[dkey]
                            entry["last_seen"] = dt_str
                            entry["detections"] += 1
                            if c["max_alt_m"] > entry["max_alt_m"]:
                                entry["max_alt_m"] = c["max_alt_m"]
                            if c["min_dist_m"] < entry["min_dist_m"]:
                                entry["min_dist_m"] = c["min_dist_m"]
                            if c["reg"] and not entry["reg"]:
                                entry["reg"] = c["reg"]
                            if len(c["hex"]) == 6:
                                entry["hex"] = c["hex"]
                            if c["type"] and not entry["aircraft_type"]:
                                entry["aircraft_type"] = c["type"]

                        save_discovered(discovered)

        time.sleep(20)

if __name__ == "__main__":
    main()
