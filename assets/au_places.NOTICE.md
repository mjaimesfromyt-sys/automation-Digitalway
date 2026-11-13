# Australian place data

`au_places.tsv.gz` lists Australian populated places (name, state, latitude,
longitude, population) extracted from the GeoNames `AU` dump.

Source: GeoNames, https://www.geonames.org/ (download.geonames.org/export/dump/AU.zip)
Licence: Creative Commons Attribution 4.0 — https://creativecommons.org/licenses/by/4.0/

Changes: kept feature class P (populated places), dropped historical,
abandoned and destroyed places, mapped admin1 codes to state abbreviations,
rounded coordinates to 4 decimal places.

It is used to locate the searched town and its nearby suburbs without
calling an external service.
