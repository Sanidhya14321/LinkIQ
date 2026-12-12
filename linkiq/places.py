"""Place names and their codes, from fixed tables (no model): "Texas" is TX to a weather API, and "TX" is Texas.
Used by systems.grounded, so a tool input written as a code still has to come from the question, just in either form."""
from __future__ import annotations

US_STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California", "CO": "Colorado",
    "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia", "FL": "Florida", "GA": "Georgia", "HI": "Hawaii",
    "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana",
    "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi",
    "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey",
    "NM": "New Mexico", "NY": "New York", "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma",
    "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota",
    "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington",
    "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming", "PR": "Puerto Rico",
}
COUNTRIES = {  # ISO 3166 alpha-2 for the countries most often asked about; more can be added without code changes
    "US": "United States", "GB": "United Kingdom", "DE": "Germany", "FR": "France", "IT": "Italy", "ES": "Spain",
    "PT": "Portugal", "NL": "Netherlands", "BE": "Belgium", "CH": "Switzerland", "AT": "Austria", "SE": "Sweden",
    "NO": "Norway", "DK": "Denmark", "FI": "Finland", "IE": "Ireland", "PL": "Poland", "CZ": "Czech Republic",
    "CA": "Canada", "MX": "Mexico", "BR": "Brazil", "AR": "Argentina", "CL": "Chile", "VE": "Venezuela", "IN": "India",
    "CN": "China", "JP": "Japan", "KR": "South Korea", "AU": "Australia", "NZ": "New Zealand", "ZA": "South Africa",
    "NG": "Nigeria", "EG": "Egypt", "SG": "Singapore", "HU": "Hungary",
}


def names_for(code: str) -> list[str]:
    """Every name a code stands for (CA is California and Canada: both are offered, the question must say one)."""
    c = code.strip().upper()
    return [n for n in (US_STATES.get(c), COUNTRIES.get(c)) if n]


def codes_for(name: str) -> list[str]:
    n = name.strip().lower()
    return [c for table in (US_STATES, COUNTRIES) for c, v in table.items() if v.lower() == n]
