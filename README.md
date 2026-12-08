# 🌍 Luxemburg Umwelt-Dashboard

Interaktives Dashboard für die Stadt Luxemburg und Umgebung – läuft komplett im Browser, ohne Backend, ohne API-Keys (optionaler RainViewer-Key nur für die Radar-Karte).

## Funktionen
- **Wetter**: Live-Werte, 7-Tage-Vorhersage mit Temperaturbalken, Sonnenauf-/untergang, gefühlte Temperatur, Windrichtung, animierte Wetterszene
- **Mondphasen**: aktuell und 7 Tage, lokal astronomisch berechnet und als SVG gezeichnet
- **Regenradar & Nowcast**: minutengenaue 15-Minuten-Regenprognose (key-los), optionale animierte Radar-Karte (RainViewer, kostenloser Key)
- **Luftqualität**: europäischer AQI, PM2.5, PM10, NO₂, O₃, CO, Staub mit Ampelsystem
- **UV & Strahlung**: UV-Index, Einordnung, Strahlenschutz-Infos
- **Pollen**: Erle, Birke, Gräser, Beifuß, Olive, Ambrosia
- **Wetterwarnungen**: automatisch abgeleitet (Sturm, Starkregen, Gewitter, Hitze, Frost, Glatteis)
- **GPS-Standort** oder Ortsauswahl (Luxemburg-Stadt, Esch, Differdingen, Echternach, Wiltz)
- **Auto-Refresh** alle 5 Minuten

## Datenquellen
- [Open-Meteo Weather API](https://open-meteo.com) (offene Daten, CAMS/ECMWF)
- [RainViewer](https://www.rainviewer.com) (optional, für die Radar-Karte)

## Nutzung
Einfach `index.html` im Browser öffnen – oder über GitHub Pages veröffentlichen.

## Hinweis
Werte sind Modellprognosen; für behördliche Messwerte siehe emwelt.lu.
