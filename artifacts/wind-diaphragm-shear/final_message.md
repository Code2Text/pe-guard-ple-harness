The completed lateral design package for Building A2 (Northern Divide Data Campus, Lewis and Clark County, Montana) has been generated, verified, and written to disk.

### Deliverable
- **`/filesystem/final_batch4__structural_task5_wind_diaphragm_shear__blind/output/submission.zip`** (`368,642` bytes) containing the exact five flat members:
  1. `lateral_schedule.xlsx` — 9 worksheets matching `templates/lateral_schedule_template.xlsx` (`DeckZones`: 12, `ChordSchedule`: 12, `Piers`: 73 active piers, `ShearWalls`: 72, `Diaphragm`: 216 at `0.25/0.50/0.75`, `Chords`: 144, `Drift`: 24 `X/Y`, `Convergence`: 3 `L1/L2/L3`, `Cost`: 26 itemized rows summing to installed cost with no subtotal/total row). Zero blank cells, `TBD`/`N/A`, `NaN`/`Inf`, or negative magnitudes.
  2. `diaphragm_plan.dxf` — building grid in feet (`SW` origin, `X+` east, `Y+` north), all 7 required layers (`S-GRID`, `S-DIAP-ZONE`, `S-DIAP-SHEAR`, `S-WALL-REAC`, `S-CHRD`, `S-COLL`, `S-ANNO-TEXT`), separate `TRANSVERSE` (`W01`) and `LONGITUDINAL` (`W07`) roof diaphragm plans with station unit shears, wall reactions, chords/collectors, deck zones, and explicit `ASD (0.6W)` title block/notes.
  3. `constraint_register.xlsx` — sheet `Register`, 6 required columns, **125 rows** (≤ 150 cap), 1 governing document per row, ≤ 3 clauses and ≤ 8 numeric tokens per row across all columns, excluding all superseded/archived/other-building documents (`Rev0`, `RevA`, `Rev1`, `HallB_Lateral_Study_2023.pdf`, and un-reissued `PC-S01`). `125/125` clauses matched verbatim in source texts.
  4. `calculations.pdf` — 11 pages, 8.5 × 11 in portrait, covering design basis, wind pressures, parapet/screen-wall cantilever transfer, as-built precast panel/pier stiffness & stability, `DIAPH-MT 1.0` / `VE-1` verification, `L1–L3` convergence plot, `W01`/`W07` unit shear contour maps, deck/chord DCR checks and chart, deflection/drift checks, cost breakdown, and complete schedules. Explicitly states all reported loads are **ASD (`0.6W`)**.
  5. `design_basis.md` — both required Markdown tables (`| item | value | source |` with exact item keys `Kzt`, `Ke`, `q_h_psf`, `screen_wall_top_ft`, `asbuilt_opening_panel`, `asd_combination`, `omega_d`, `analysis_method`, `mesh_level`, and `| line | governing scenario |`), package summary, and prose documenting 12 resolved document conflicts.

---

### Governing Parameters & As-Built Resolutions
- **Code & Wind (strength level; reported as ASD via `0.6W`):** `2021 IBC` (ARM 24.301.131), `ASCE/SEI 7-16`, Risk Category `III`, `V = 115 mph`, Exposure `C`, `Kd = 0.85` (`NDDC-AHJ-014`); `Kzt = 1.19` (`TS-2026-02 §4`); `z_g = 3940.0 ft` NAVD 88 → `Ke = 0.8671` (`ALTA-2025-77 §1`, `EOR-NDDC-A2-S01 §4.4`); `Kz(28 ft) = 0.9681`, `q_h = 28.75 psf`, `q_p(31 ft) = 29.37 psf`, `q_p(36 ft) = 30.31 psf`. Enclosed `GCpi = ±0.18` cancels in net MWFRS lateral force and is excluded.
- **As-Built Geometry (`NDDC-A2_Federated_Model_2026.ifc`, `SR-2026-118`, `Roof_Line_Scan_2026-08-14.ply`):** Gross footprint `40,800 sf` (with `60 × 40 ft` NE generator yard notch), less `40 × 30 ft` mechanical well opening = **`39,600 sf`** net (`Z43 = 1,200 sf` per `S-201` Note 8); solid precast screen wall `N108–N111` at **`36.00 ft`** (`z/h = 32/28 = 1.1429`); field-cut opening `S14-O1` (`194.5–202.5 ft`, `2.5 ft` active left leg kept, `1.5 ft` right leg **neglected** per §5.4); `63` panels, **`73` active piers**. Wall line `E2` orientation (`outward = (-1, 0)`, `inward = (+1, 0)`) is consistent across `WT-2026-07_Cp_by_azimuth.csv`, `A-301` Rev C, and the 2026 IFC extrusion.
- **Governing Scenario per Wall Line (max `|reaction_kips|`):** `S: W07`, `E: W10`, `N1: W07`, `W: W01`, `N2: W08`, `E2: W01`.

---

### Analysis Verification, Design Performance & Cost
- **`VE-1` Benchmark Verification (`DIAPH-MT 1.0`):** `240 / 273` elements/nodes, `20.00 kips` resultant, `10.00 / 10.00 kips` end reactions, `185.23 plf` peak shear (published `185.2`), `2.571 kips` peak chord force (`2.57`), `0.16690 in` max Y displacement (`0.1669`).
- **Mesh Convergence (`W` reaction under `W01`):** `L1 (10.0 ft, 396 el) = 48.149 kips`, `L2 (5.0 ft, 1,584 el) = 48.371 kips`, `L3 (2.5 ft, 6,336 el) = 48.451 kips` → **`L2 → L3 = 0.165%`** (`≤ 5.0%` limit). Global force equilibrium residual `≤ 2.70e-11 kips` across all 12 scenarios (`W01–W12`).
- **Roof Deck Design (4 distinct types ≤ 4 cap, `omega_d = 2.35`, `Z22 G' × 1.15`):**
  - `D22-36/4-2`: `Z11, Z13, Z22, Z32, Z43`
  - `D22-36/4-4`: `Z21, Z23, Z31`
  - `D22-36/7-4`: `Z33, Z41, Z42`
  - `D18-36/9-5`: `Z12`
  - Peak zone unit shear **DCR = `0.977`** (`Z43`, ≤ `1.00`).
- **Chords & Collectors:** `C-E2 = PL10x3/4` (distributes shear across `E201–E204` so all panels clear `B1`), all other 11 lines `PL3x3/8`. Peak axial **DCR = `0.602`** (`C-N2`, ≤ `1.00`).
- **Precast Panels & Connections (`KRS-CN`):** Peak `B1` base shear **DCR = `0.963`** (`E201`, `0.952` at L3, ≤ `1.00`); **`141` `E1` embeds**; **`9` `T1` tie-downs** (`N110, N112, N201, N202, N204, E201, E202, E203, E204`), peak tie-down **DCR = `0.323`** (≤ `1.00`). Panels without tie-downs stay below `M_ot / M_res = 0.968` (`N111`).
- **Deflection & Drift:** Max relative diaphragm deflection = **`0.3917 in (X)`**, **`0.5434 in (Y)`** (`≤ 0.5500 in`, also `0.5463 in` at L3); max pier drift = **`0.0402 in`** (`≤ h/400 = 0.8400 in`). Sensitivity check using `4 ft` `EAy` spacing in `Z22` remains fully feasible (`td = 9`, `emb = 141`, `defl_y = 0.5425 in`, `base_dcr = 0.963`).
- **Total Installed Cost (`Cost` sheet sum):** **`$208,729.54`** (`$208,729.53` unrounded; Deck `$143,934.00` + Chords/Collectors `$16,660.54` + `E1` Embeds `$26,085.00` + `T1` Tie-Downs `$22,050.00`) — **`$101,270.46` below** the `$310,000` cap and `$82,186` below the infeasible uniform `D20-36/7-4 + PL8x1/2` baseline.

### Verification Gate
- `audit_deliverables` passed on `/filesystem/final_batch4__structural_task5_wind_diaphragm_shear__blind/output/submission.zip`: `passed: true`, `hard_failures: []`, `warnings: []`, `member_count: 5`, `nested_audited: 4`, `nested_failed: 0`.
- Custom QA checks (`/tmp/qa_audit.py`) verified exact template sheet/header parity, cost reconciliation, `≥ 2.0 ft` pier widths, DXF layer/text requirements, 8.5 × 11 portrait PDF dimensions and required sections, Markdown tables, and `125/125` register clause matches.