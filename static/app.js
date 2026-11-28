const state = {
  mode: "all",
  operator: "all",
  include: { public: true, private: true },
  map: null,
  markersLayer: null,
  stopMarkers: {},
  originSelection: null, // { lat, lon, label }
  destSelection: null,   // { lat, lon, label }
  lastQueryKind: null,   // "stops" | "route"
  lastRouteData: null,
  selectedOptionIndex: 0,
  activeInputTarget: "origin",
};

const els = {
  feedMeta: document.getElementById("feedMeta"),
  searchForm: document.getElementById("searchForm"),
  originInput: document.getElementById("originInput"),
  destInput: document.getElementById("destInput"),
  originSuggest: document.getElementById("originSuggest"),
  destSuggest: document.getElementById("destSuggest"),
  swapBtn: document.getElementById("swapBtn"),
  searchBtn: document.getElementById("searchBtn"),
  geoBtn: document.getElementById("geoBtn"),
  presetsRow: document.getElementById("presetsRow"),
  modePills: document.getElementById("modePills"),
  operatorPills: document.getElementById("operatorPills"),
  includePills: document.getElementById("includePills"),
  radiusSelect: document.getElementById("radiusSelect"),
  dateInput: document.getElementById("dateInput"),
  timeInput: document.getElementById("timeInput"),
  nowBtn: document.getElementById("nowBtn"),
  statusBanner: document.getElementById("statusBanner"),
  locationSummary: document.getElementById("locationSummary"),
  alternativesBar: document.getElementById("alternativesBar"),
  resultsContainer: document.getElementById("resultsContainer"),
  mapContainer: document.getElementById("map"),
  scheduleModal: document.getElementById("scheduleModal"),
  modalBackdrop: document.getElementById("modalBackdrop"),
  closeModalBtn: document.getElementById("closeModalBtn"),
  modalTitle: document.getElementById("modalTitle"),
  modalSubtitle: document.getElementById("modalSubtitle"),
  modalRouteFilters: document.getElementById("modalRouteFilters"),
  modalBody: document.getElementById("modalBody"),
};

function setDefaultDateTime() {
  const now = new Date();
  const yyyy = now.getFullYear();
  const mm = String(now.getMonth() + 1).padStart(2, "0");
  const dd = String(now.getDate()).padStart(2, "0");
  const hh = String(now.getHours()).padStart(2, "0");
  const min = String(now.getMinutes()).padStart(2, "0");
  els.dateInput.value = `${yyyy}-${mm}-${dd}`;
  els.timeInput.value = `${hh}:${min}`;
}

function initMap() {
  if (typeof window.L === "undefined") {
    els.mapContainer.innerHTML = `
      <div class="map-offline-fallback">
        <strong>Mapa interactivo no disponible sin conexión externa</strong>
        <p>Las rutas, paradas cercanas y horarios oficiales (TIB y EMT Palma) siguen funcionando normalmente.</p>
      </div>
    `;
    return;
  }

  state.map = L.map("map", { zoomControl: true }).setView([39.62, 2.95], 10);
  L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
    maxZoom: 19,
    attribution: "&copy; OpenStreetMap",
  }).addTo(state.map);
  state.markersLayer = L.layerGroup().addTo(state.map);
}

function showStatus(message, type = "info") {
  if (!message) {
    els.statusBanner.classList.add("hidden");
    els.statusBanner.textContent = "";
    return;
  }
  els.statusBanner.className = `status-banner ${type}`;
  els.statusBanner.textContent = message;
  els.statusBanner.classList.remove("hidden");
}

function escapeHtml(text) {
  return String(text ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function formatDistance(meters) {
  if (meters >= 1000) {
    return `${(meters / 1000).toFixed(2)} km`;
  }
  return `${meters} m`;
}

function formatDuration(minutes) {
  if (minutes < 60) return `${minutes} min`;
  const h = Math.floor(minutes / 60);
  const m = minutes % 60;
  return m > 0 ? `${h} h ${m} min` : `${h} h`;
}

function formatMinutesUntil(minutes) {
  if (minutes === 0) return "inminente";
  if (minutes < 60) return `en ${minutes} min`;
  const h = Math.floor(minutes / 60);
  const m = minutes % 60;
  return `en ${h}h ${m}m`;
}

function operatorBadgeHtml(op) {
  const code = String(op || "TIB").toUpperCase();
  const cls = code === "EMT" ? "op-emt" : "op-tib";
  return `<span class="op-badge ${cls}">${escapeHtml(code)}</span>`;
}

function getStopMarkerColor(stop) {
  const modes = new Set((stop.routes || []).map((r) => r.mode_key));
  if (modes.has("train")) return "#005192";
  if (modes.has("metro")) return "#eab308";
  if (stop.operator === "EMT") return "#0284c7";
  return "#ea2423";
}

function renderNearbyMap(location, radiusMeters, stops) {
  if (!state.map || !state.markersLayer) return;
  state.markersLayer.clearLayers();
  state.stopMarkers = {};

  L.circleMarker([location.lat, location.lon], {
    radius: 9,
    fillColor: "#10b981",
    color: "#ffffff",
    weight: 3,
    fillOpacity: 1,
  })
    .bindPopup(`<strong>Origen</strong><br>${escapeHtml(location.display_name)}`)
    .addTo(state.markersLayer);

  L.circle([location.lat, location.lon], {
    radius: radiusMeters,
    color: "#102a43",
    weight: 1.5,
    dashArray: "6 6",
    fillColor: "#3b82f6",
    fillOpacity: 0.06,
  }).addTo(state.markersLayer);

  const bounds = [[location.lat, location.lon]];
  for (const stop of stops) {
    bounds.push([stop.lat, stop.lon]);
    const lines = (stop.routes || []).map((r) => r.route_short_name).join(", ");
    const marker = L.circleMarker([stop.lat, stop.lon], {
      radius: 8,
      fillColor: getStopMarkerColor(stop),
      color: "#ffffff",
      weight: 2,
      fillOpacity: 0.95,
    }).bindPopup(
      `<strong>${escapeHtml(stop.operator || "TIB")} · ${escapeHtml(stop.stop_name)}</strong><br>` +
        `${formatDistance(stop.distance_m)} (${stop.walk_minutes} min a pie)<br>` +
        `Líneas: ${escapeHtml(lines || "N/D")}`
    );
    marker.on("click", () => highlightStopCard(stop.stop_id));
    marker.addTo(state.markersLayer);
    state.stopMarkers[stop.stop_id] = marker;
  }

  if (bounds.length > 1) {
    state.map.fitBounds(bounds, { padding: [36, 36], maxZoom: 16 });
  } else {
    state.map.setView([location.lat, location.lon], 15);
  }
}

function renderRouteMap(origin, destination, option) {
  if (!state.map || !state.markersLayer) return;
  state.markersLayer.clearLayers();
  state.stopMarkers = {};

  const bounds = [
    [origin.lat, origin.lon],
    [destination.lat, destination.lon],
  ];

  L.circleMarker([origin.lat, origin.lon], {
    radius: 10,
    fillColor: "#10b981",
    color: "#ffffff",
    weight: 3,
    fillOpacity: 1,
  })
    .bindPopup(`<strong>Origen</strong><br>${escapeHtml(origin.display_name)}`)
    .addTo(state.markersLayer);

  L.circleMarker([destination.lat, destination.lon], {
    radius: 10,
    fillColor: "#7c3aed",
    color: "#ffffff",
    weight: 3,
    fillOpacity: 1,
  })
    .bindPopup(`<strong>Destino</strong><br>${escapeHtml(destination.display_name)}`)
    .addTo(state.markersLayer);

  if (option && option.legs) {
    for (const leg of option.legs) {
      if (leg.type === "walk") {
        const pts = [
          [leg.from_lat, leg.from_lon],
          [leg.to_lat, leg.to_lon],
        ];
        pts.forEach((p) => bounds.push(p));
        L.polyline(pts, {
          color: "#475569",
          weight: 4,
          dashArray: "6 8",
          opacity: 0.85,
        })
          .bindPopup(`A pie: ${formatDistance(leg.distance_m)} (${leg.duration_min} min)`)
          .addTo(state.markersLayer);
      } else if (leg.type === "transit") {
        const pts = (leg.stops_path || []).map((s) => [s.lat, s.lon]);
        if (pts.length >= 2) {
          pts.forEach((p) => bounds.push(p));
          L.polyline(pts, {
            color: leg.route_color || "#ea2423",
            weight: 6,
            opacity: 0.92,
          })
            .bindPopup(
              `<strong>${escapeHtml(leg.route_short_name)}</strong> (${escapeHtml(leg.mode_label)})<br>` +
                `${escapeHtml(leg.from_stop.stop_name)} → ${escapeHtml(leg.to_stop.stop_name)}`
            )
            .addTo(state.markersLayer);
        }

        [leg.from_stop, leg.to_stop].forEach((s, idx) => {
          L.circleMarker([s.lat, s.lon], {
            radius: 7,
            fillColor: leg.route_color || "#ea2423",
            color: "#ffffff",
            weight: 2,
            fillOpacity: 1,
          })
            .bindPopup(
              `<strong>${idx === 0 ? "Subida" : "Bajada"}: ${escapeHtml(s.stop_name)}</strong><br>` +
                `Línea ${escapeHtml(leg.route_short_name)} · ${idx === 0 ? leg.departure_time : leg.arrival_time}`
            )
            .addTo(state.markersLayer);
        });
      }
    }
  }

  state.map.fitBounds(bounds, { padding: [42, 42], maxZoom: 15 });
}

function highlightStopCard(stopId) {
  document.querySelectorAll(".stop-card.highlighted").forEach((el) => el.classList.remove("highlighted"));
  const card = document.querySelector(`.stop-card[data-stop-id="${CSS.escape(stopId)}"]`);
  if (card) {
    card.classList.add("highlighted");
    card.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }
}

function focusStopOnMap(stopId) {
  const marker = state.stopMarkers[stopId];
  if (marker && state.map) {
    state.map.setView(marker.getLatLng(), 16, { animate: true });
    marker.openPopup();
  }
  highlightStopCard(stopId);
}

function renderNearbyResults(data) {
  const { location, alternatives, query_params: qp, stops } = data;
  state.lastQueryKind = "stops";
  state.originSelection = { lat: location.lat, lon: location.lon, label: location.display_name };

  els.locationSummary.innerHTML = `
    <h2>Paradas cerca de: ${escapeHtml(location.display_name)}</h2>
    <div class="location-meta">
      (${location.lat.toFixed(5)}, ${location.lon.toFixed(5)}) ·
      Radio ${formatDistance(qp.radius_m)} ·
      ${escapeHtml(qp.date)} a las ${escapeHtml(qp.time)} ·
      <strong>${stops.length}</strong> ${stops.length === 1 ? "parada cercana" : "paradas cercanas"}
    </div>
  `;
  els.locationSummary.classList.remove("hidden");

  renderAlternatives(alternatives, "origin");

  if (stops.length === 0) {
    els.resultsContainer.innerHTML = `
      <div class="empty-state">
        <h2>Sin paradas dentro de ${formatDistance(qp.radius_m)}</h2>
        <p>Prueba a ampliar la distancia máxima a pie (por ejemplo a 2 km o 3.5 km) o selecciona «Todos» en el filtro de transporte.</p>
      </div>
    `;
    renderNearbyMap(location, qp.radius_m, []);
    return;
  }

  els.resultsContainer.innerHTML = stops
    .map((stop) => {
      const routeBadges = (stop.routes || [])
        .map(
          (r) =>
            `<span class="line-badge" style="background:${escapeHtml(r.route_color)};color:${escapeHtml(r.route_text_color)}" title="${escapeHtml(r.mode_label)} · ${escapeHtml(r.route_long_name)}">${escapeHtml(r.route_short_name)}</span>`
        )
        .join("");

      let departuresHtml = `<div class="departures-title">Sin salidas restantes para esta fecha</div>`;
      if (stop.departures && stop.departures.length > 0) {
        const title = stop.departures_outside_window
          ? "Próximas salidas del día (fuera de las próximas 3 horas):"
          : "Próximas salidas programadas:";
        const rows = stop.departures
          .map(
            (d) => `
            <div class="dep-row">
              <div class="dep-left">
                <span class="line-badge" style="background:${escapeHtml(d.route_color)};color:${escapeHtml(d.route_text_color)}">${escapeHtml(d.route_short_name)}</span>
                <span class="dep-headsign" title="${escapeHtml(d.route_long_name)}">→ ${escapeHtml(d.headsign)}</span>
              </div>
              <div class="dep-time">
                ${escapeHtml(d.departure_time)}
                <span class="dep-countdown">${formatMinutesUntil(d.minutes_until)}</span>
              </div>
            </div>
          `
          )
          .join("");
        departuresHtml = `<div class="departures-title">${title}</div><div class="departures-list">${rows}</div>`;
      }

      const tibLink = stop.stop_url
        ? `<a href="${escapeHtml(stop.stop_url)}" target="_blank" rel="noopener">Ficha oficial ${stop.operator === "EMT" ? "EMT Palma" : "TIB"} ↗</a>`
        : `<span></span>`;

      return `
        <article class="stop-card" data-stop-id="${escapeHtml(stop.stop_id)}">
          <div class="stop-header">
            <div>
              <h3 class="stop-title">${operatorBadgeHtml(stop.operator)} ${escapeHtml(stop.stop_name)}</h3>
              <div class="stop-sub">
                ${stop.stop_code ? `Código parada: ${escapeHtml(stop.stop_code)}` : `ID: ${escapeHtml(stop.stop_id)}`}
                ${stop.zone_id ? ` · Zona ${escapeHtml(stop.zone_id)}` : ""}
              </div>
            </div>
            <div class="distance-badge">
              ${formatDistance(stop.distance_m)}<br />
              <small>${stop.walk_minutes} min a pie</small>
            </div>
          </div>

          <div class="routes-row">${routeBadges || '<span class="stop-sub">Sin líneas activas</span>'}</div>

          <div class="departures-box">${departuresHtml}</div>

          <div class="stop-actions">
            <div>
              <button type="button" class="btn btn-secondary open-schedule-btn" data-stop-id="${escapeHtml(stop.stop_id)}">
                Horario completo del día
              </button>
              <button type="button" class="btn btn-ghost focus-map-btn" data-stop-id="${escapeHtml(stop.stop_id)}">
                Ver en mapa
              </button>
            </div>
            ${tibLink}
          </div>
        </article>
      `;
    })
    .join("");

  els.resultsContainer.querySelectorAll(".open-schedule-btn").forEach((btn) => {
    btn.addEventListener("click", () => openStopScheduleModal(btn.dataset.stopId));
  });
  els.resultsContainer.querySelectorAll(".focus-map-btn").forEach((btn) => {
    btn.addEventListener("click", () => focusStopOnMap(btn.dataset.stopId));
  });

  renderNearbyMap(location, qp.radius_m, stops);
}

function renderRouteResults(data) {
  const {
    origin,
    destination,
    origin_alternatives: origAlts,
    destination_alternatives: destAlts,
    query_params: qp,
    direct_walk: directWalk,
    origin_stops_count: origStopsCount,
    dest_stops_count: destStopsCount,
  } = data;
  const options = data.options || [];
  const privateOptions = data.private_options || [];
  const include = qp.include || ["public", "private"];
  const wantsPublic = include.includes("public");
  const wantsPrivate = include.includes("private");

  state.lastQueryKind = "route";
  state.lastRouteData = data;
  state.selectedOptionIndex = 0;
  state.originSelection = { lat: origin.lat, lon: origin.lon, label: origin.display_name };
  state.destSelection = { lat: destination.lat, lon: destination.lon, label: destination.display_name };

  const heading = wantsPublic
    ? wantsPrivate
      ? "Transporte público y taxi/Uber"
      : "3 mejores opciones en transporte público"
    : "Taxi y Uber";
  const walkInfo = directWalk
    ? ` · Distancia directa a pie: ${formatDistance(directWalk.distance_m)} (~${formatDuration(directWalk.duration_min)})`
    : "";
  els.locationSummary.innerHTML = `
    <h2>${heading}: ${escapeHtml(origin.display_name)} → ${escapeHtml(destination.display_name)}</h2>
    <div class="location-meta">
      Salida desde ${escapeHtml(qp.date)} a las ${escapeHtml(qp.time)}
      ${wantsPublic ? ` · Radio parada ≤ ${formatDistance(qp.radius_m)}` : ""}${walkInfo}
    </div>
  `;
  els.locationSummary.classList.remove("hidden");

  const combinedAlts = [
    ...(origAlts || []).slice(0, 2).map((a) => ({ ...a, role: "origin" })),
    ...(destAlts || []).slice(0, 2).map((a) => ({ ...a, role: "dest" })),
  ];
  renderAlternatives(combinedAlts);

  const privateCards = privateOptions.map((p) => renderPrivateCardHtml(p)).join("");
  const disclaimerHtml = privateOptions.length
    ? `<p class="private-disclaimer">${escapeHtml(data.private_disclaimer || "")}</p>`
    : "";

  // Solo taxi/Uber: tarjetas en dos columnas a todo el ancho
  if (!wantsPublic) {
    els.resultsContainer.innerHTML = `
      <section class="private-section private-grid">${privateCards}</section>
      ${disclaimerHtml}
    `;
    renderRouteMap(origin, destination, null);
    return;
  }

  let publicEmptyHtml = "";
  if (options.length === 0) {
    let reason = "No se encontraron combinaciones de transporte público (TIB o EMT Palma) en las próximas 5 horas para este trayecto.";
    if (origStopsCount === 0 || destStopsCount === 0) {
      reason = `No hay paradas dentro de ${formatDistance(qp.radius_m)} en ${origStopsCount === 0 ? "el origen" : "el destino"}. Prueba a ampliar la distancia máxima a pie a 2 km o 3.5 km.`;
    }
    publicEmptyHtml = `
      <div class="empty-state">
        <h2>Sin rutas de transporte público disponibles</h2>
        <p>${reason}</p>
      </div>
    `;
  }

  const firstPublic = options.length ? renderPublicOptionCardHtml(options[0], 0) : publicEmptyHtml;
  const restPublic = options.slice(1).map((opt, i) => renderPublicOptionCardHtml(opt, i + 1)).join("");

  if (privateCards) {
    // Opción 1 de transporte público en paralelo con taxi y Uber
    els.resultsContainer.innerHTML = `
      <div class="compare-row">
        <div class="compare-main">${firstPublic}</div>
        <aside class="compare-side private-section">
          <h3 class="private-title">Alternativa privada</h3>
          ${privateCards}
        </aside>
      </div>
      ${restPublic}
      ${disclaimerHtml}
    `;
  } else {
    els.resultsContainer.innerHTML = firstPublic + restPublic;
  }

  els.resultsContainer.querySelectorAll(".route-card").forEach((card) => {
    card.addEventListener("click", (e) => {
      if (e.target.closest(".inline-sched-btn")) return;
      const idx = Number(card.dataset.optionIndex);
      state.selectedOptionIndex = idx;
      els.resultsContainer.querySelectorAll(".route-card").forEach((c) => c.classList.remove("selected"));
      card.classList.add("selected");
      renderRouteMap(origin, destination, options[idx]);
    });
  });

  els.resultsContainer.querySelectorAll(".inline-sched-btn").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      openStopScheduleModal(btn.dataset.stopId, btn.dataset.routeId || null);
    });
  });

  renderRouteMap(origin, destination, options[0] || null);
}

function renderPublicOptionCardHtml(opt, idx) {
  const chainHtml = opt.legs
    .filter((l) => l.type === "transit")
    .map(
      (l) =>
        `${operatorBadgeHtml(l.operator)} <span class="line-badge" style="background:${escapeHtml(l.route_color)};color:${escapeHtml(l.route_text_color)}">${escapeHtml(l.mode_label)} ${escapeHtml(l.route_short_name)}</span>`
    )
    .join('<span class="chain-arrow">→</span>');

  const transferText =
    opt.transfers === 0
      ? "Directo (sin transbordos)"
      : opt.transfers === 1
      ? "1 transbordo"
      : `${opt.transfers} transbordos`;

  const legsHtml = opt.legs
    .map((leg) => {
      if (leg.type === "walk") {
        return `
          <div class="leg-item walk">
            <div class="leg-time-col">${escapeHtml(leg.start_time)}</div>
            <div class="leg-detail-col">
              <strong>Camina ${formatDistance(leg.distance_m)}</strong> (${leg.duration_min} min)
              <div class="leg-sub">De ${escapeHtml(leg.from_name)} a ${escapeHtml(leg.to_name)}</div>
            </div>
          </div>
        `;
      }
      return `
        <div class="leg-item">
          <div class="leg-time-col">
            ${escapeHtml(leg.departure_time)}<br />
            <small style="color:var(--muted)">${escapeHtml(leg.arrival_time)}</small>
          </div>
          <div class="leg-detail-col">
            <div>
              ${operatorBadgeHtml(leg.operator)}
              <span class="line-badge" style="background:${escapeHtml(leg.route_color)};color:${escapeHtml(leg.route_text_color)}">${escapeHtml(leg.route_short_name)}</span>
              <strong>${escapeHtml(leg.from_stop.stop_name)} → ${escapeHtml(leg.to_stop.stop_name)}</strong>
            </div>
            <div class="leg-sub">
              Dirección ${escapeHtml(leg.headsign)} · ${leg.duration_min} min (${leg.num_stops} ${leg.num_stops === 1 ? "parada" : "paradas"}) ·
              <button type="button" class="btn-ghost inline-sched-btn" data-stop-id="${escapeHtml(leg.from_stop.stop_id)}" data-route-id="${escapeHtml(leg.route_id)}" style="padding:0;font-size:0.8rem">
                Ver horarios parada
              </button>
            </div>
          </div>
        </div>
      `;
    })
    .join("");

  return `
    <article class="route-card ${idx === 0 ? "selected" : ""}" data-option-index="${idx}">
      <div class="route-card-header">
        <div>
          <div class="route-rank-row">
            <span class="rank-pill ${idx === 0 ? "best" : ""}">Opción ${opt.rank}${opt.badge && !opt.badge.startsWith("Opción") ? ` · ${escapeHtml(opt.badge)}` : ""}</span>
            <span class="route-times">${escapeHtml(opt.departure_time)} → ${escapeHtml(opt.arrival_time)}</span>
          </div>
          <div class="route-metrics">
            ${transferText} · A pie: ${formatDistance(opt.walk_distance_m)} (${opt.walk_minutes} min)
          </div>
        </div>
        <div class="route-duration-box">
          <div class="route-duration-main">${formatDuration(opt.total_duration_min)}</div>
          <div class="route-metrics">1ª salida ${escapeHtml(opt.first_boarding_time)}</div>
        </div>
      </div>

      <div class="route-chain">${chainHtml}</div>

      <div class="legs-timeline">${legsHtml}</div>
    </article>
  `;
}

function formatEuros(value) {
  return `${Number(value).toFixed(2).replace(".", ",")} €`;
}

function renderPrivateCardHtml(p) {
  const supplements = (p.supplements || [])
    .map((s) => ` + ${escapeHtml(s.label)} ${formatEuros(s.amount_eur)}`)
    .join("");
  const minNote = p.airport_minimum_applied
    ? ` · Mínimo desde aeropuerto ${formatEuros(p.price_min_eur)}`
    : "";
  const sourceNote = p.distance_source === "osrm" ? "por carretera" : "estimados";
  const action = p.booking_url
    ? `<a class="btn btn-secondary private-action" href="${escapeHtml(p.booking_url)}" target="_blank" rel="noopener">Pedir en Uber ↗</a>`
    : "";
  return `
    <article class="private-card private-${escapeHtml(p.kind)}">
      <div class="private-head">
        <span class="private-pill">${escapeHtml(p.label)}</span>
        <span class="private-price">${formatEuros(p.price_min_eur)} – ${formatEuros(p.price_max_eur)}</span>
      </div>
      <div class="route-times">${escapeHtml(p.departure_time)} → ${escapeHtml(p.arrival_time)}</div>
      <div class="route-metrics">
        ~${formatDuration(p.duration_min)} en coche · ${formatDistance(p.distance_m)} ${sourceNote}
      </div>
      <div class="leg-sub">
        ${escapeHtml(p.tariff_label)}: ${formatEuros(p.flag_fall_eur)} + ${formatEuros(p.per_km_eur)}/km${supplements}${minNote}.
        ${escapeHtml(p.description)}
      </div>
      ${action}
    </article>
  `;
}

function renderAlternatives(alternatives, defaultRole = "origin") {
  if (!alternatives || alternatives.length === 0) {
    els.alternativesBar.classList.add("hidden");
    els.alternativesBar.innerHTML = "";
    return;
  }

  els.alternativesBar.innerHTML =
    `<span>¿Querías decir otra ubicación?</span>` +
    alternatives
      .map((alt) => {
        const role = alt.role || defaultRole;
        const prefix = role === "dest" ? "Destino: " : "Origen: ";
        return `<button type="button" class="preset-chip alt-loc-btn" data-role="${role}" data-lat="${alt.lat}" data-lon="${alt.lon}" data-name="${escapeHtml(alt.display_name)}">${prefix}${escapeHtml(alt.display_name)}</button>`;
      })
      .join("");
  els.alternativesBar.classList.remove("hidden");

  els.alternativesBar.querySelectorAll(".alt-loc-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const sel = { lat: Number(btn.dataset.lat), lon: Number(btn.dataset.lon), label: btn.dataset.name };
      if (btn.dataset.role === "dest") {
        state.destSelection = sel;
        els.destInput.value = sel.label;
      } else {
        state.originSelection = sel;
        els.originInput.value = sel.label;
      }
      executeSearch();
    });
  });
}

async function openStopScheduleModal(stopId, routeId = null) {
  const dateVal = els.dateInput.value;
  const params = new URLSearchParams();
  if (dateVal) params.set("date", dateVal);
  if (routeId) params.set("route_id", routeId);

  els.modalTitle.textContent = "Cargando horario...";
  els.modalSubtitle.textContent = "";
  els.modalRouteFilters.innerHTML = "";
  els.modalBody.innerHTML = "<p>Consultando salidas programadas...</p>";
  els.scheduleModal.classList.remove("hidden");

  try {
    const resp = await fetch(`/api/stops/${encodeURIComponent(stopId)}/schedule?${params.toString()}`);
    const data = await resp.json();
    if (!resp.ok) {
      els.modalBody.innerHTML = `<p>${escapeHtml(data.error || "No se pudo cargar el horario.")}</p>`;
      return;
    }

    els.modalTitle.textContent = data.stop.stop_name;
    els.modalSubtitle.textContent = `Horario completo del día ${data.date} · ${data.departures.length} salidas`;

    els.modalRouteFilters.innerHTML =
      `<button type="button" class="pill ${!routeId ? "active" : ""}" data-route-id="">Todas (${data.routes.length})</button>` +
      data.routes
        .map(
          (r) =>
            `<button type="button" class="pill ${routeId === r.route_id ? "active" : ""}" data-route-id="${escapeHtml(r.route_id)}">${escapeHtml(r.route_short_name)} · ${escapeHtml(r.mode_label)}</button>`
        )
        .join("");

    els.modalRouteFilters.querySelectorAll(".pill").forEach((pill) => {
      pill.addEventListener("click", () => {
        openStopScheduleModal(stopId, pill.dataset.routeId || null);
      });
    });

    if (data.departures.length === 0) {
      els.modalBody.innerHTML = "<p>No hay expediciones programadas para esta selección.</p>";
      return;
    }

    els.modalBody.innerHTML = `
      <div class="timetable-grid">
        ${data.departures
          .map(
            (d) => `
          <div class="timetable-slot">
            <span class="line-badge" style="background:${escapeHtml(d.route_color)};color:${escapeHtml(d.route_text_color)}">${escapeHtml(d.route_short_name)}</span>
            <div>
              <strong>${escapeHtml(d.departure_time)}</strong>${d.after_midnight ? " <small>(+1d)</small>" : ""}
              <div class="stop-sub">${escapeHtml(d.headsign)}</div>
            </div>
          </div>
        `
          )
          .join("")}
      </div>
    `;
  } catch {
    els.modalBody.innerHTML = `<p>Error de red al consultar el horario.</p>`;
  }
}

function closeScheduleModal() {
  els.scheduleModal.classList.add("hidden");
}

async function executeSearch() {
  const origText = els.originInput.value.trim();
  const destText = els.destInput.value.trim();

  if (!origText && !state.originSelection) {
    showStatus("Introduce una dirección de origen en Mallorca.", "error");
    return;
  }

  const hasDest = Boolean(destText || state.destSelection);
  if (!state.include.public && !hasDest) {
    showStatus("Indica un destino para calcular el precio en taxi o Uber.", "error");
    return;
  }

  els.originSuggest.classList.add("hidden");
  els.destSuggest.classList.add("hidden");
  els.searchBtn.disabled = true;

  try {
    if (hasDest) {
      const includeList = Object.keys(state.include).filter((k) => state.include[k]);
      showStatus(
        state.include.public
          ? state.include.private
            ? "Calculando transporte público (TIB + EMT Palma) y taxi/Uber..."
            : "Calculando las 3 mejores opciones (TIB + EMT Palma)..."
          : "Calculando precio estimado en taxi y Uber...",
        "info"
      );
      const params = new URLSearchParams();
      if (state.originSelection) {
        params.set("orig_lat", String(state.originSelection.lat));
        params.set("orig_lon", String(state.originSelection.lon));
        params.set("orig_q", state.originSelection.label || origText);
      } else {
        params.set("orig_q", origText);
      }

      if (state.destSelection) {
        params.set("dest_lat", String(state.destSelection.lat));
        params.set("dest_lon", String(state.destSelection.lon));
        params.set("dest_q", state.destSelection.label || destText);
      } else {
        params.set("dest_q", destText);
      }

      params.set("radius", els.radiusSelect.value);
      params.set("mode", state.mode);
      params.set("operator", state.operator);
      params.set("max_options", "3");
      params.set("include", includeList.join(","));
      if (els.dateInput.value) params.set("date", els.dateInput.value);
      if (els.timeInput.value) params.set("time", els.timeInput.value);

      const resp = await fetch(`/api/route?${params.toString()}`);
      const data = await resp.json();
      if (!resp.ok) {
        showStatus(data.error || "No se pudo calcular la ruta.", "error");
        return;
      }
      showStatus("");
      renderRouteResults(data);
    } else {
      showStatus("Buscando paradas cercanas (TIB + EMT Palma) y horarios...", "info");
      const params = new URLSearchParams();
      if (state.originSelection) {
        params.set("lat", String(state.originSelection.lat));
        params.set("lon", String(state.originSelection.lon));
        params.set("q", state.originSelection.label || origText);
      } else {
        params.set("q", origText);
      }
      params.set("radius", els.radiusSelect.value);
      params.set("mode", state.mode);
      params.set("operator", state.operator);
      if (els.dateInput.value) params.set("date", els.dateInput.value);
      if (els.timeInput.value) params.set("time", els.timeInput.value);

      const resp = await fetch(`/api/search?${params.toString()}`);
      const data = await resp.json();
      if (!resp.ok) {
        showStatus(data.error || "No se pudo completar la búsqueda.", "error");
        return;
      }
      showStatus("");
      renderNearbyResults(data);
    }
  } catch {
    showStatus("Error de conexión con el servidor local.", "error");
  } finally {
    els.searchBtn.disabled = false;
  }
}

function setupAutocomplete(inputEl, dropdownEl, role) {
  let timer = null;
  inputEl.addEventListener("focus", () => {
    state.activeInputTarget = role;
  });
  inputEl.addEventListener("input", () => {
    if (role === "origin") state.originSelection = null;
    else state.destSelection = null;

    clearTimeout(timer);
    const q = inputEl.value.trim();
    if (q.length < 2) {
      dropdownEl.classList.add("hidden");
      return;
    }
    timer = setTimeout(async () => {
      try {
        const resp = await fetch(`/api/suggest?q=${encodeURIComponent(q)}`);
        const data = await resp.json();
        const stops = data.stops || [];
        if (stops.length === 0) {
          dropdownEl.classList.add("hidden");
          return;
        }
        dropdownEl.innerHTML = stops
          .map(
            (s) => `
          <button type="button" class="suggest-item" data-lat="${s.stop_lat}" data-lon="${s.stop_lon}" data-name="${escapeHtml(s.stop_name)}">
            <span>${escapeHtml(s.stop_name)}</span>
            <small>${escapeHtml(s.operator || "TIB")} · ${escapeHtml(s.stop_code || s.stop_id)}</small>
          </button>
        `
          )
          .join("");
        dropdownEl.classList.remove("hidden");
        dropdownEl.querySelectorAll(".suggest-item").forEach((btn) => {
          btn.addEventListener("click", () => {
            const sel = {
              lat: Number(btn.dataset.lat),
              lon: Number(btn.dataset.lon),
              label: btn.dataset.name,
            };
            inputEl.value = sel.label;
            if (role === "origin") state.originSelection = sel;
            else state.destSelection = sel;
            dropdownEl.classList.add("hidden");
          });
        });
      } catch {
        dropdownEl.classList.add("hidden");
      }
    }, 220);
  });
}

async function initHealthAndPresets() {
  try {
    const resp = await fetch("/api/health");
    const data = await resp.json();
    if (data.feed) {
      const f = data.feed;
      const ops = (f.operators || ["TIB"]).join(" + ");
      els.feedMeta.textContent = `${ops} · ${f.stops_count} paradas · ${f.routes_count} líneas`;
    }
    for (const preset of data.presets || []) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "preset-chip";
      btn.textContent = preset.label;
      btn.addEventListener("click", () => {
        const sel = { lat: preset.lat, lon: preset.lon, label: preset.query };
        if (state.activeInputTarget === "dest") {
          els.destInput.value = preset.query;
          state.destSelection = sel;
        } else {
          els.originInput.value = preset.query;
          state.originSelection = sel;
        }
      });
      els.presetsRow.appendChild(btn);
    }
  } catch {
    els.feedMeta.textContent = "Error al leer estado GTFS";
  }
}

function syncIncludePills() {
  els.includePills.querySelectorAll(".pill.toggle").forEach((pill) => {
    const on = Boolean(state.include[pill.dataset.include]);
    pill.classList.toggle("active", on);
    pill.setAttribute("aria-pressed", String(on));
  });
  // Los filtros de modo y operador solo afectan al transporte público
  const publicOff = !state.include.public;
  [els.modePills, els.operatorPills].forEach((group) => {
    group.classList.toggle("is-disabled", publicOff);
    group.querySelectorAll(".pill").forEach((p) => {
      p.disabled = publicOff;
    });
  });
}

function bindEvents() {
  setupAutocomplete(els.originInput, els.originSuggest, "origin");
  setupAutocomplete(els.destInput, els.destSuggest, "dest");

  els.searchForm.addEventListener("submit", (e) => {
    e.preventDefault();
    executeSearch();
  });

  els.swapBtn.addEventListener("click", () => {
    const tmpText = els.originInput.value;
    const tmpSel = state.originSelection;
    els.originInput.value = els.destInput.value;
    state.originSelection = state.destSelection;
    els.destInput.value = tmpText;
    state.destSelection = tmpSel;
    if (els.originInput.value.trim()) {
      executeSearch();
    }
  });

  document.querySelectorAll(".route-preset-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.originSelection = {
        lat: Number(btn.dataset.origLat),
        lon: Number(btn.dataset.origLon),
        label: btn.dataset.orig,
      };
      state.destSelection = {
        lat: Number(btn.dataset.destLat),
        lon: Number(btn.dataset.destLon),
        label: btn.dataset.dest,
      };
      els.originInput.value = btn.dataset.orig;
      els.destInput.value = btn.dataset.dest;
      executeSearch();
    });
  });

  document.addEventListener("click", (e) => {
    if (!e.target.closest(".autocomplete-wrap")) {
      els.originSuggest.classList.add("hidden");
      els.destSuggest.classList.add("hidden");
    }
  });

  els.modePills.querySelectorAll(".pill").forEach((pill) => {
    pill.addEventListener("click", () => {
      els.modePills.querySelectorAll(".pill").forEach((p) => p.classList.remove("active"));
      pill.classList.add("active");
      state.mode = pill.dataset.mode;
      if (state.lastQueryKind) {
        executeSearch();
      }
    });
  });

  els.includePills.querySelectorAll(".pill.toggle").forEach((pill) => {
    pill.addEventListener("click", () => {
      const key = pill.dataset.include;
      const next = { ...state.include, [key]: !state.include[key] };
      if (!next.public && !next.private) {
        showStatus("Debe quedar al menos un tipo de transporte seleccionado.", "error");
        return;
      }
      state.include = next;
      syncIncludePills();
      if (state.lastQueryKind) {
        executeSearch();
      }
    });
  });

  els.operatorPills.querySelectorAll(".pill").forEach((pill) => {
    pill.addEventListener("click", () => {
      els.operatorPills.querySelectorAll(".pill").forEach((p) => p.classList.remove("active"));
      pill.classList.add("active");
      state.operator = pill.dataset.operator;
      if (state.lastQueryKind) {
        executeSearch();
      }
    });
  });

  [els.radiusSelect, els.dateInput, els.timeInput].forEach((el) => {
    el.addEventListener("change", () => {
      if (state.lastQueryKind) {
        executeSearch();
      }
    });
  });

  els.nowBtn.addEventListener("click", () => {
    setDefaultDateTime();
    if (state.lastQueryKind) {
      executeSearch();
    }
  });

  els.geoBtn.addEventListener("click", () => {
    if (!navigator.geolocation) {
      showStatus("Tu navegador no soporta geolocalización.", "error");
      return;
    }
    showStatus("Obteniendo tu ubicación actual...", "info");
    navigator.geolocation.getCurrentPosition(
      (pos) => {
        const lat = pos.coords.latitude;
        const lon = pos.coords.longitude;
        els.originInput.value = `${lat.toFixed(5)}, ${lon.toFixed(5)}`;
        state.originSelection = { lat, lon, label: "Mi ubicación actual" };
        executeSearch();
      },
      () => {
        showStatus("No se pudo obtener tu ubicación. Escribe una dirección manualmente.", "error");
      },
      { enableHighAccuracy: true, timeout: 8000 }
    );
  });

  els.closeModalBtn.addEventListener("click", closeScheduleModal);
  els.modalBackdrop.addEventListener("click", closeScheduleModal);
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") closeScheduleModal();
  });
}

setDefaultDateTime();
initMap();
bindEvents();
initHealthAndPresets();
