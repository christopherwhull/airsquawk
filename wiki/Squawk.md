# Squawk Tab

The Squawk tab analyzes squawk code transitions to understand aircraft operational modes and emergency situations.

## Features

- **Time-based Filtering**: Preset windows for 1 hour, 6 hours, 24 hours, 7 days, or custom date ranges
- **Categorized Transitions**: Squawk codes organized by aviation categories:
  - **EMERGENCY (7500/7600/7700)**: Unlawful interference, radio failure, or general emergency
  - **VFR (1200)**: Visual Flight Rules
  - **IFR LOW (0000-1777)**: Lower code range, excluding VFR and special codes
  - **IFR HIGH (2000-7777)**: Upper code range, excluding special codes
  - **OTHER**: Non-standard or unidentified codes
- **Transition Lists**: Shows aircraft changing from one squawk code to another within the time period

## Usage

1. Select a time period using preset buttons or custom start/end times
2. Click "Refresh" to load squawk transition data
3. Review transitions by category to identify operational patterns or emergencies
4. Each transition shows the aircraft ICAO, old code, new code, and timestamp

Each transition appears once: emergency codes take precedence, followed by VFR,
IFR LOW, IFR HIGH, and OTHER, considering both the old and new codes. Each
category displays its total and up to its newest 2,000 transitions. LOW and
HIGH are code-range labels, not indicators of an aircraft's altitude or
confirmed flight rules.

## API Endpoints

- `/api/squawk-transitions`: Returns squawk code transition data for the specified time range

## Squawk Code Categories

- **1200**: VFR (Visual Flight Rules)
- **0000-1777**: Lower code range (excluding 1200)
- **2000-7777**: Upper code range (excluding emergency codes)
- **7500**: Hijacking
- **7600**: Radio failure
- **7700**: General emergency
- **Other codes**: Various operational or non-standard codes

## Aviation Significance

Squawk codes provide important information about aircraft status and intentions. Monitoring transitions helps identify:
- Changes in flight rules (VFR to IFR)
- Emergency situations
- Air traffic control communications
- Operational procedures