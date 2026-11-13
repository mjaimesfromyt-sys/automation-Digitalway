# Place data (towns, suburbs, regions, countries)

Files: `world_places.tsv.gz`, `world_admin1.tsv.gz`, `world_countries.tsv`

Source: GeoNames, https://www.geonames.org/ (download.geonames.org/export/dump/):
`cities500.zip` (populated places worldwide with population > 500 or seats of
government), `AU.zip` (all Australian populated places, including suburbs),
`admin1CodesASCII.txt` (states/provinces/regions) and `countryInfo.txt`.

Licence: Creative Commons Attribution 4.0 — https://creativecommons.org/licenses/by/4.0/

Changes: kept feature class P (populated places), dropped historical,
abandoned and destroyed places, removed duplicates, kept only name, ASCII
name, country, region code, coordinates (4 decimals) and population.

Used to locate the searched town and its nearby suburbs/towns without
calling an external service.
