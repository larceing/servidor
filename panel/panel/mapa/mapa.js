// El mapa del servidor: un edificio de plantas con una ficha por pieza, y una tabla para analizar.
// No sabe nada de ninguna app: todo llega en `datos`.
//   datos.plantas    [{id, nombre, reparto}]  de arriba abajo; mismo `reparto` = mismos sitios
//   datos.tipos      [{id, nombre}]  los filtros de arriba; una pieza puede ser de varios
//   datos.piezas     [{id, sitio, nombre, corto, planta, zona, cliente, tipos, icono|simbolo, desc,
//                      s, que, datos: [[nombre, valor]], version, mem, tope}]
//                    s = viva | aviso | caida | abre (contesta, pero nadie comprueba que vaya bien) | sinvig (no se sabe) | apagada (a propósito)
//                    un valor de `datos` puede ser {t: segundos}: una fecha, que sale en la hora de quien mira
//                    pasadas = sus últimas ejecuciones, una letra por cada una (v bien, c fallo), si es un flujo
//   datos.conexiones [{de, a, si, corta, base, ficha}]  `de` usa `a`; `si` = qué pasa si falla;
//   datos.cambios    [{t, id, nombre, s, que}]  lo que ha caído o se ha recuperado, lo último primero
//   pieza.historia   [estado…] sus últimos latidos; pieza.dia y pieza.mes = % de los latidos que fueron bien
//                    corta = sin eso no va; base = solo se dibuja si viene al caso; ficha = declarada, sin ver

const esc = s => String(s ?? '').replace(/[&<>"']/g, c => '&#' + c.charCodeAt(0) + ';');
const TXT = { viva: 'Bien', aviso: 'Aviso', caida: 'Fallo', abre: 'Solo contesta', sinvig: 'Sin vigilar', apagada: 'Apagada' }, PESO = { caida: 0, aviso: 1, sinvig: 2, abre: 3, viva: 4, apagada: 5 };
const fecha = t => new Date(t * 1000).toLocaleString('es', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }), valor = v => v?.t ? fecha(v.t) : v;
const llano = s => String(s).normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();

/** El estado de cada pieza: el suyo, y si algo falla (o se simula), a quién alcanza. */
export function calcular(datos, simulado) {
  const est = {}, cola = [];
  for (const p of datos.piezas) { est[p.id] = { s: p.s || 'viva', que: p.que }; if (p.s === 'caida') cola.push(p.id); }
  if (simulado) { est[simulado] = { s: 'caida', que: 'Simulacro: no responde' }; cola.push(simulado); }
  const causas = [...cola];
  while (cola.length) { const c = cola.shift(); for (const x of datos.conexiones) if (x.a === c && est[x.de] && est[x.de].s !== 'caida' && est[x.de].s !== 'apagada' && !est[x.de].por) {
    est[x.de] = { s: 'aviso', que: x.si, por: c }; if (x.corta) cola.push(x.de); } }
  return { est, causas };
}

/** Reparte las zonas en columnas de tres; dos zonas de una sola pieza comparten columna. */
function repartir(datos, FILAS) {
  const PASO = 2.35, HONDO = 3, sitios = {}, zonas = [];
  const grupos = new Map();   // plantas con los mismos sitios comparten reparto
  for (const pl of datos.plantas) {
    const ps = datos.piezas.filter(p => p.planta === pl.id), k = pl.reparto || pl.id;
    if (!grupos.has(k)) grupos.set(k, { pls: [], zs: new Map() });
    const g = grupos.get(k); g.pls.push(pl.id);
    for (const p of ps) { if (!g.zs.has(p.zona)) g.zs.set(p.zona, new Set()); g.zs.get(p.zona).add(p.sitio); }
  }
  let ancho = 0;
  for (const g of grupos.values()) {
    const cols = [];
    for (const [nombre, set] of g.zs) {
      const ids = [...set], ult = cols.at(-1);
      if (ids.length === 1 && ult?.solas && ult.zs.length < FILAS) ult.zs.push({ nombre, ids });
      else cols.push({ solas: ids.length === 1, n: Math.ceil(ids.length / FILAS), zs: [{ nombre, ids }] });
    }
    const W = cols.reduce((s, c) => s + c.n * PASO + .35, -.35); ancho = Math.max(ancho, W);
    let x = -W / 2;
    for (const c of cols) {
      const w = c.n * PASO;
      c.zs.forEach((z, j) => {
        const fondo = FILAS * HONDO / c.zs.length, z0 = -FILAS / 2 * HONDO + fondo * j;
        const filas = c.solas ? 1 : Math.min(FILAS, Math.ceil(z.ids.length / c.n));
        z.ids.forEach((id, i) => { const col = i % c.n, fila = Math.floor(i / c.n);
          sitios[g.pls[0] + id] = [x + PASO * (col + .5), z0 + fondo * (fila + .5) / filas - .3]; });
        for (const pl of g.pls) { zonas.push({ pl, nombre: z.nombre, x: x + w / 2, z: z0 + fondo / 2, w: w - .12, d: fondo - (c.zs.length > 1 ? .2 : 0) });
          z.ids.forEach(id => { sitios[pl + id] = sitios[g.pls[0] + id]; }); }
      });
      x += w + .35;
    }
  }
  return { sitios, zonas, ancho, fondo: FILAS * HONDO };
}

export async function montarMapa(raiz, datos, op = {}) {
  raiz.classList.add('mapa'); const tinta = getComputedStyle(raiz).getPropertyValue('--tinta');
  for (const p of datos.piezas) p.icono ||= p.icono_url || '';
  for (const p of datos.piezas) if (!p.icono && p.simbolo) { const c = document.createElement('canvas'); c.width = c.height = 128; const g = c.getContext('2d'); g.fillStyle = g.strokeStyle = tinta; if (simbolo(g, p.simbolo)) p.icono = c.toDataURL(); }
  const P = Object.fromEntries(datos.piezas.map(p => [p.id, p])), clientes = [...new Set(datos.piezas.map(p => p.cliente).filter(Boolean))];
  const S = { pl: null, sel: null, sim: null, tipo: '', cliente: '', estado: '', q: '', orden: 's', baja: false, vista: '', vis: null };
  let E, escena = null;
  const opc = (id, t, l) => `<select id="${id}" aria-label="${t}"><option value="">${t}: todos</option>${l.map(([v, n]) => `<option value="${esc(v)}">${esc(n)}</option>`).join('')}</select>`;
  raiz.innerHTML = `<div class="m-cab"><span class="m-bola"></span><div role="status"><h2></h2><p></p></div><button data-ayuda>Cómo se usa</button></div>
    <div class="m-tipos" role="group" aria-label="Filtrar por tipo"></div>
    <div class="m-filtros"><input id="m-q" type="search" placeholder="Buscar: nombre, imagen, dominio…" aria-label="Buscar" autocomplete="off">${opc('m-cliente', 'Cliente', clientes.map(c => [c, c]))}${opc('m-estado', 'Estado', Object.entries(TXT))}<button data-limpiar hidden>Quitar filtros</button>
      <div class="m-vista" role="group" aria-label="Vista"><button data-vista="">Mapa</button><button data-vista="tabla">Tabla</button><button data-vista="latidos">Latidos</button></div></div>
    <div class="m-esc"><div class="m-aviso">Cargando el mapa…</div><div class="m-nom" aria-hidden="true"></div>
      <div class="m-plantas" role="group" aria-label="Plantas">${[{ id: '', nombre: 'Todo' }, ...datos.plantas].map(p => `<button data-pl="${esc(p.id)}">${esc(p.nombre)}</button>`).join('')}</div>
      <div class="m-zoom"><button data-z=".82" aria-label="Acercar">+</button><button data-z="1.22" aria-label="Alejar">−</button></div></div>
    <div class="m-tabla" hidden></div>
    <div class="m-panel" aria-label="Detalle" tabindex="-1"></div>
    <div class="m-sim" role="group" aria-label="Simulacro" hidden><span></span><button data-fin>Quitar la prueba</button></div>
    <dialog class="m-ayuda" aria-labelledby="m-ayuda-t"><h2 id="m-ayuda-t">Cómo se usa el mapa</h2><dl>${[['Bien', 'Se ha comprobado que funciona.'], ['Solo contesta', 'Abre su puerto, pero nada comprueba que vaya bien por dentro.'], ['Aviso', 'Funciona, pero conviene mirarlo.'], ['Fallo', 'No funciona, o abre otra cosa.'], ['Sin vigilar', 'No se sabe cómo está. No quiere decir que vaya bien.'], ['Apagada', 'Está parada a propósito. No es un fallo y no se visita.'], ['¿Y si falla?', 'Elige una pieza y mira a quién afectaría. Es una prueba: no para nada en el servidor.'], ['Tabla', 'Para ordenar y comparar todas las piezas.'], ['Latidos', 'La última hora, minuto a minuto.'], ['Flujos y tareas', 'Los flujos activos de n8n y las tareas del servidor. Cuenta cómo acabó su última ejecución, no lo que hacen por dentro.'], ['Quién lo ve', 'Solo IT. El permiso se vuelve a comprobar cada 15 minutos.']].map(([a, b]) => `<dt>${a}</dt><dd>${b}</dd>`).join('')}</dl><form method="dialog"><button class="cerrar">Cerrar</button></form></dialog>`;
  const q = s => raiz.querySelector(s), nom = id => P[id].nombre, planta = id => datos.plantas.find(x => x.id === P[id].planta).nombre;
  const ico = id => `<span class="m-ico ${E.est[id].s}" style="--c:var(--${E.est[id].s})">${P[id].icono ? `<img src="${esc(P[id].icono)}" alt="">` : esc(P[id].nombre[0])}</span>`;
  const fila = (id, sub) => `<li><button class="f" data-id="${esc(id)}">${ico(id)}<span>${esc(nom(id))}<small>${esc(sub)}</small></span></button></li>`;
  const texto = id => E.est[id].que || { viva: 'Responde bien', abre: 'Contesta, pero nada comprueba que vaya bien', sinvig: 'En marcha, pero nada comprueba que vaya bien' }[E.est[id].s] || TXT[E.est[id].s];
  const pasa = (p, sinTipo) => (sinTipo || !S.tipo || p.tipos.includes(S.tipo)) && (!S.cliente || p.cliente === S.cliente) && (!S.estado || E.est[p.id].s === S.estado) && (!S.q || llano([p.nombre, p.desc, p.cliente, p.zona, ...(p.datos || []).flat().map(valor)].join(' ')).includes(llano(S.q)));
  const cuenta = l => { const c = { caida: 0, aviso: 0, sinvig: 0, abre: 0, viva: 0, apagada: 0 }; l.forEach(p => c[E.est[p.id].s]++); return c; };
  const n = (k, u, v) => k + ' ' + (k === 1 ? u : v);

  function pintar() {
    E = calcular(datos, S.sim);
    const hay = S.tipo || S.cliente || S.estado || S.q, vis = datos.piezas.filter(p => pasa(p)); S.vis = hay ? new Set(vis.map(p => p.id)) : null;
    const t = cuenta(datos.piezas), af = Object.values(E.est).filter(e => e.por).length;
    q('.m-cab h2').textContent = S.sim ? 'Simulacro: ' + nom(S.sim) + ' no responde' : t.caida || t.aviso ? [t.caida && n(t.caida, 'fallo', 'fallos'), t.aviso && n(t.aviso, 'aviso', 'avisos')].filter(Boolean).join(' y ') : 'Todo correcto';
    q('.m-cab p').textContent = S.sim ? (af ? `Afectaría a ${n(af, 'pieza', 'piezas')}. En tu servidor no ha pasado nada.` : 'No afectaría a ninguna otra pieza.') : `De ${datos.piezas.length} piezas, ${t.viva} van bien${t.abre ? `, ${t.abre} solo contestan` : ''}${t.apagada ? `, ${n(t.apagada, 'está apagada', 'están apagadas')} a propósito` : ''} y ${t.sinvig} están sin vigilar.`;
    const b = q('.m-bola'); b.style.setProperty('--c', `var(--${t.caida ? 'caida' : t.aviso ? 'aviso' : 'viva'})`); b.classList.toggle('quieta', !!t.caida);
    q('.m-sim').hidden = !S.sim; q('.m-sim span').textContent = S.sim ? `Prueba en marcha: ${nom(S.sim)} no responde. Es de mentira.` : '';   // siempre a la vista, aunque se haya bajado por la página
    q('[data-limpiar]').hidden = !hay;
    q('.m-tipos').innerHTML = datos.tipos.map(x => { const l = datos.piezas.filter(p => p.tipos.includes(x.id) && pasa(p, true)), c = cuenta(l);
      return `<button data-tipo="${esc(x.id)}" aria-pressed="${S.tipo === x.id}"><b>${l.length}</b> ${esc(x.nombre)}<span class="m-barra">${Object.entries(c).filter(([, v]) => v).map(([k, v]) => `<i class="${k}" style="flex:${v}"></i>`).join('')}</span><small>${[c.caida && n(c.caida, 'fallo', 'fallos'), c.aviso && n(c.aviso, 'aviso', 'avisos'), c.abre && n(c.abre, 'solo contesta', 'solo contestan'), c.sinvig && c.sinvig + ' sin vigilar', c.apagada && n(c.apagada, 'apagada', 'apagadas')].filter(Boolean).join(', ') || (l.length ? 'todo bien' : 'ninguno')}</small></button>`; }).join('');
    raiz.querySelectorAll('[data-pl]').forEach(x => x.setAttribute('aria-pressed', x.dataset.pl === (S.pl || '')));
    raiz.querySelectorAll('[data-vista]').forEach(x => x.setAttribute('aria-pressed', x.dataset.vista === S.vista));
    q('.m-esc').hidden = !!S.vista; q('.m-tabla').hidden = !S.vista;
    if (S.vista === 'tabla') tabla(vis); if (S.vista === 'latidos') latidos(vis); panel(vis, hay); escena?.aplicar();
  }

  const COL = [['s', 'Estado', p => PESO[E.est[p.id].s]], ['nombre', 'Nombre', p => p.nombre], ['tipo', 'Tipo', p => datos.tipos.find(t => t.id === p.tipos[0]).uno], ['planta', 'Dónde', p => planta(p.id)], ['cliente', 'De quién', p => p.cliente || ''], ['version', 'Versión', p => p.version || ''], ['mem', 'Memoria', p => p.mem ?? -1], ['usan', 'La usan', p => datos.conexiones.filter(x => x.a === p.id).length]];
  function tabla(vis) {
    const f = COL.find(c => c[0] === S.orden)[2], l = [...vis].sort((a, b) => { const x = f(a), y = f(b); return (typeof x === 'number' ? x - y : x.localeCompare(y, 'es')) * (S.baja ? -1 : 1) || a.nombre.localeCompare(b.nombre, 'es'); });
    q('.m-tabla').innerHTML = `<table><thead><tr>${COL.map(([k, t]) => `<th aria-sort="${S.orden === k ? (S.baja ? 'descending' : 'ascending') : 'none'}"><button data-orden="${k}">${t}${S.orden === k ? (S.baja ? ' ↓' : ' ↑') : ''}</button></th>`).join('')}</tr></thead><tbody>${l.map(p => { const e = E.est[p.id], pc = p.tope ? Math.round(p.mem / p.tope * 100) : 0;
      return `<tr${p.id === S.sel ? ' class="sel"' : ''}><td><span class="m-et" style="--c:var(--${e.s})">${TXT[e.s]}</span></td><td><button class="m-ir" data-id="${esc(p.id)}">${esc(p.nombre)}</button></td>${COL.slice(2, 6).map(c => `<td>${esc(c[2](p)) || '–'}</td>`).join('')}<td class="num">${p.mem == null ? '–' : `${p.mem} MB${p.tope ? `<small>${pc} % de ${p.tope}</small>` : '<small>sin límite</small>'}`}</td><td class="num">${COL[7][2](p)}</td></tr>`; }).join('')}</tbody></table>${l.length ? '' : '<p class="s">Nada coincide con esos filtros.</p>'}`;
  }

  // como en Uptime Kuma: una fila por pieza con sus últimos latidos
  const pct = v => v == null ? '–' : String(Math.floor(v * 100) / 100).replace('.', ',') + ' %';
  const tiraDe = (l, que) => `<span class="m-tira" role="img" aria-label="${l.length} ${que}: ${n(l.filter(x => x === 'caida').length, 'fallo', 'fallos')}">${[...Array(Math.max(0, 60 - l.length)).fill(''), ...l].map(x => `<i class="${x || 'nada'}"></i>`).join('')}</span>`, tira = p => tiraDe(p.historia, 'latidos');
  function latidos(vis) {
    const l = [...vis].sort((a, b) => PESO[E.est[a.id].s] - PESO[E.est[b.id].s] || a.nombre.localeCompare(b.nombre, 'es'));
    q('.m-tabla').innerHTML = `<p class="m-nota">Cada barra es un latido: uno por minuto, la última hora. El porcentaje es la parte de los latidos que fue bien${datos.desde ? `, desde el ${esc(datos.desde.split('-').reverse().join('/'))} como mucho` : ''}.</p><div class="m-lat m-latc" aria-hidden="true"><span>Estado</span><span>Nombre</span><span>Última hora</span><span class="num">24 horas</span><span class="num">30 días</span></div><ul class="m-lat">${l.map(p => { const s = E.est[p.id].s;
      return `<li><button data-id="${esc(p.id)}"><span class="m-et" style="--c:var(--${s})">${TXT[s]}</span><b>${esc(p.nombre)}</b>${tira(p)}<span class="num" aria-label="24 horas: ${pct(p.dia)}">${pct(p.dia)}</span><span class="num mes" aria-label="30 días: ${pct(p.mes)}">${pct(p.mes)}</span></button></li>`; }).join('')}</ul>${l.length ? '' : '<p class="m-nota">Nada coincide con esos filtros.</p>'}`;
  }

  function panel(vis, hay) {
    const id = S.sel; let h = '';
    if (id) {
      const p = P[id], e = E.est[id], cad = []; for (let k = e.por; k; k = E.est[k].por) cad.push(nom(k));
      const usa = datos.conexiones.filter(x => x.de === id && P[x.a]), la = datos.conexiones.filter(x => x.a === id && P[x.de]), so = x => x.ficha ? ' (según su ficha)' : '';
      h = `<button data-volver>Volver</button><div class="m-tit">${ico(id)}<div><h3>${esc(p.nombre)}</h3><span class="s">${esc([planta(id), p.cliente].filter(Boolean).join(' · '))}</span></div></div><p>${esc(p.desc)}</p>
        <p class="m-est" style="--c:var(--${e.s})">${esc(texto(id))}</p>${cad.length ? `<p class="s">Viene de: ${cad.map(esc).join(', que depende de ')}</p>` : ''}
        ${p.datos?.length ? `<dl>${p.datos.map(([a, b]) => `<dt>${esc(a)}</dt><dd>${esc(valor(b))}</dd>`).join('')}</dl>` : ''}
        ${p.pasadas ? `<h4>${p.pasadas.length === 1 ? 'Última ejecución' : `Últimas ${p.pasadas.length} ejecuciones`}</h4>${tiraDe([...p.pasadas].map(x => x === 'c' ? 'caida' : 'viva'), 'ejecuciones')}` : ''}
        ${p.historia?.length ? `<h4>Última hora</h4>${tira(p)}<p class="s">Bien el ${pct(p.dia)} en 24 horas y el ${pct(p.mes)} en 30 días.</p>` : ''}
        ${S.sim === id ? '<button data-fin>Quitar la prueba</button>' : `<button data-sim="${esc(id)}">¿Y si falla?</button>`}
        ${usa.length ? `<h4>Necesita (${usa.length})</h4><ul>${usa.map(x => fila(x.a, 'Si falla: ' + x.si[0].toLowerCase() + x.si.slice(1) + so(x))).join('')}</ul>` : ''}
        ${la.length ? `<h4>La usan (${la.length})</h4><ul>${la.map(x => fila(x.de, 'Si falla: ' + x.si[0].toLowerCase() + x.si.slice(1) + so(x))).join('')}</ul>` : ''}`;
    } else {
      const ve = vis.filter(p => !S.pl || p.planta === S.pl).sort((a, b) => PESO[E.est[a.id].s] - PESO[E.est[b.id].s]), m = ve.filter(p => PESO[E.est[p.id].s] < 2);
      if (m.length) h += `<h4>Mira esto primero</h4><ul>${m.map(p => fila(p.id, texto(p.id))).join('')}</ul>`;
      if (!hay && !S.pl && !S.sim && datos.cambios?.length) h += `<h4>Últimos cambios</h4><ul>${datos.cambios.filter(x => P[x.id]).slice(0, 5).map(x => fila(x.id, `${fecha(x.t)}: ${x.s === 'caida' ? 'falló. ' + x.que : 'se recuperó'}`)).join('')}</ul>`;
      if (hay) { const o = ve.filter(p => !m.includes(p)); h += o.length ? `<h4>${m.length ? 'El resto' : 'Resultados'} (${o.length})</h4><ul>${o.map(p => fila(p.id, [TXT[E.est[p.id].s], planta(p.id), p.cliente].filter(Boolean).join(' · '))).join('')}</ul>` : m.length ? '' : '<p>Nada coincide con esos filtros.</p>'; }
      else for (const pl of datos.plantas) { const ps = ve.filter(p => p.planta === pl.id); if (!ps.length) continue; const c = cuenta(ps);
        h += `<h4>${esc(pl.nombre)}: ${c.viva} de ${ps.length} bien</h4><div class="m-chips">${ps.map(p => `<button data-id="${esc(p.id)}" title="${esc(p.nombre)}" aria-label="${esc(p.nombre + ': ' + TXT[E.est[p.id].s])}">${ico(p.id)}</button>`).join('')}</div>`; }
    }
    q('.m-panel').innerHTML = h;
  }
  const elegir = id => { S.sel = id; if (id && S.pl && P[id].planta !== S.pl) S.pl = null; pintar(); q('.m-panel').scrollTop = 0; };
  raiz.addEventListener('click', ev => {
    const d = ev.target.closest('button')?.dataset; if (!d) return;
    if ('id' in d) return elegir(d.id); if ('ayuda' in d) return q('.m-ayuda').showModal(); if ('z' in d) return escena?.zoom(+d.z); if ('volver' in d) return elegir(null);
    if ('pl' in d) { S.pl = d.pl || null; S.sel = null; } else if ('tipo' in d) { S.tipo = S.tipo === d.tipo ? '' : d.tipo; S.sel = null; }
    else if ('vista' in d) S.vista = d.vista; else if ('orden' in d) { S.baja = S.orden === d.orden ? !S.baja : d.orden === 'mem' || d.orden === 'usan'; S.orden = d.orden; }
    else if ('sim' in d) { S.sim = d.sim; S.sel = null; S.pl = null; S.tipo = S.cliente = S.estado = S.q = ''; campos(); } else if ('fin' in d) S.sim = null;
    else if ('limpiar' in d) { S.tipo = S.cliente = S.estado = S.q = ''; campos(); } else return;
    pintar();
  });
  raiz.addEventListener('keydown', ev => { if (ev.key === 'Escape' && S.sim) { S.sim = null; pintar(); } });
  const campos = () => { q('#m-q').value = S.q; q('#m-cliente').value = S.cliente; q('#m-estado').value = S.estado; };
  for (const [i, k] of [['q', 'q'], ['cliente', 'cliente'], ['estado', 'estado']]) q('#m-' + i).addEventListener('input', e => { S[k] = e.target.value; S.sel = null; pintar(); });
  const forma = d => JSON.stringify([d.piezas.map(p => [p.id, p.planta, p.zona, p.corto]), d.conexiones]);
  /** Datos nuevos con las mismas piezas: solo cambia el estado, sin mover la cámara ni perder el sitio. False si hay que montarlo otra vez. */
  function poner(d) {
    if (forma(d) !== forma(datos)) return false;
    for (const p of d.piezas) Object.assign(P[p.id], p, { icono: P[p.id].icono });
    datos.cambios = d.cambios; datos.desde = d.desde;
    const sube = ['.m-panel', '.m-tabla'].map(x => [x, q(x).scrollTop]), f = document.activeElement?.closest('.m-panel [data-id],.m-tabla [data-id],.m-tipos [data-tipo]'), k = f && raiz.contains(f) && (f.dataset.id ? ['id', f.dataset.id, f.closest('.m-panel') ? '.m-panel' : '.m-tabla'] : ['tipo', f.dataset.tipo, '.m-tipos']);
    pintar(); sube.forEach(([x, y]) => { q(x).scrollTop = y; }); if (k) q(`${k[2]} [data-${k[0]}="${CSS.escape(k[1])}"]`)?.focus({ preventScroll: true });
    return true;
  }
  pintar();
  try { escena = await montarEscena(q('.m-esc'), datos, () => ({ S, E }), elegir, op); q('.m-aviso').remove(); escena.aplicar(); }
  catch (e) { console.error(e); if (q('.m-aviso')) q('.m-aviso').textContent = 'Este navegador no puede dibujar el mapa en 3D. La tabla y los filtros funcionan igual.'; }
  return { escena, S, pintar, poner, liberar: () => escena?.liberar() };
}

async function montarEscena(caja, datos, ver, elegir, op) {
  const T = await import('three'), { OrbitControls } = await import('three/addons/controls/OrbitControls.js'),
    { RoundedBoxGeometry } = await import('three/addons/geometries/RoundedBoxGeometry.js');
  const R = new T.WebGLRenderer({ antialias: true }); R.setPixelRatio(Math.min(devicePixelRatio, 2)); caja.prepend(R.domElement);
  const mundo = new T.Scene(), cam = new T.PerspectiveCamera(26, 1, 1, 200), ctl = new OrbitControls(cam, R.domElement);
  Object.assign(ctl, { enableDamping: true, enablePan: false, enableZoom: false, minPolarAngle: .1, maxPolarAngle: 1.35 }); R.domElement.style.touchAction = 'pan-y';
  mundo.add(new T.HemisphereLight(0xffffff, 0x9aa8b8, 2.3)); const sol = new T.DirectionalLight(0xffffff, 1.9); sol.position.set(-5, 12, 8); mundo.add(sol);
  const quieto = matchMedia('(prefers-reduced-motion:reduce)'), FILAS = caja.clientWidth < 620 ? 4 : 2, ALTO = FILAS * 2 + 3.5, n = datos.plantas.length;
  const Y = Object.fromEntries(datos.plantas.map((p, i) => [p.id, ((n - 1) / 2 - i) * ALTO])), rep = repartir(datos, FILAS);
  const capa = caja.querySelector('.m-nom'), et = (t, c) => { const s = document.createElement('span'); s.textContent = t; s.className = c; capa.append(s); return s; };
  const pru = document.createElement('i'); pru.hidden = true; caja.append(pru);
  const css = v => { pru.style.color = `var(--${v})`; const c = document.createElement('canvas').getContext('2d', { willReadFrequently: true }); c.fillStyle = getComputedStyle(pru).color; c.fillRect(0, 0, 1, 1); const [r, g, b] = c.getImageData(0, 0, 1, 1).data; return new T.Color().setRGB(r / 255, g / 255, b / 255, T.SRGBColorSpace); };
  const C = {}, fijos = [], suelos = [], rotulos = [];
  const losa = (w, h, d, x, y, z, c, o, pl) => { const m = new T.Mesh(new RoundedBoxGeometry(w, h, d, 3, Math.min(h / 2, .3)), new T.MeshBasicMaterial({ transparent: true, opacity: o, depthWrite: false })); m.position.set(x, y, z); mundo.add(m); suelos.push({ m, c, pl }); };
  datos.plantas.forEach((p, i) => { losa(rep.ancho + 1, .16, rep.fondo + 1, 0, Y[p.id] - .5, 0, 'losa', .62, p.id); rotulos.push({ el: et(p.nombre, 'pl'), v: new T.Vector3(-rep.ancho / 2 - .5, Y[p.id] - .4, -rep.fondo / 2 - .5), pl: p.id, pri: .5, arr: 1 }); });
  for (const z of rep.zonas) { losa(z.w, .05, z.d, z.x, Y[z.pl] - .4, z.z, 'zona', .1, z.pl); rotulos.push({ el: et(z.nombre, 'z'), v: new T.Vector3(z.x, Y[z.pl] - .4, z.z + z.d / 2 + .02), pl: z.pl, pri: 6 }); }
  // sombra de contacto
  const cs = document.createElement('canvas'); cs.width = cs.height = 64; { const g = cs.getContext('2d'), r = g.createRadialGradient(32, 32, 8, 32, 32, 32); r.addColorStop(0, 'rgba(10,20,32,.5)'); r.addColorStop(1, 'rgba(10,20,32,0)'); g.fillStyle = r; g.fillRect(0, 0, 64, 64); }
  const tSombra = new T.CanvasTexture(cs), plano = new T.PlaneGeometry(1, 1).rotateX(-Math.PI / 2);
  const gFicha = new RoundedBoxGeometry(1.42, .34, 1.42, 4, .16), gBase = new RoundedBoxGeometry(1.62, .12, 1.62, 3, .06), gOnda = new T.ShapeGeometry(marco(T, 1.62, .3)).rotateX(-Math.PI / 2);
  const dibujo = p => { const c = document.createElement('canvas'); c.width = c.height = 128; const g = c.getContext('2d'), t = new T.CanvasTexture(c); t.colorSpace = T.SRGBColorSpace; t.anisotropy = 8;
    if (p.icono) { const i = new Image(); i.onload = () => { g.drawImage(i, 0, 0, 128, 128); t.needsUpdate = true; sucio = true; }; i.src = p.icono; }
    else { g.fillStyle = getComputedStyle(caja).getPropertyValue('--tinta'); (g.font = '700 84px system-ui,sans-serif', g.textAlign = 'center', g.textBaseline = 'middle', g.fillText(p.nombre[0], 64, 70)); } return t; };
  let sucio = true;
  const mb = (o = {}) => new T.MeshBasicMaterial({ transparent: true, depthWrite: false, ...o });
  const F = datos.piezas.map((p, i) => { const [x, z] = rep.sitios[p.planta + p.sitio], g = new T.Group(), y = Y[p.planta]; g.position.set(x, y, z); mundo.add(g);
    const som = new T.Mesh(plano, mb({ map: tSombra })); som.scale.set(2.5, 1, 2.5); som.position.y = -.36;
    const base = new T.Mesh(gBase, new T.MeshStandardMaterial({ transparent: true, roughness: .5 })); base.position.y = -.22;
    const alza = new T.Group(), cubo = new T.Mesh(gFicha, new T.MeshStandardMaterial({ transparent: true, roughness: .55 })), cara = new T.Mesh(plano, mb({ map: dibujo(p) })); cara.scale.setScalar(1.02); cara.position.y = .18; alza.add(cubo, cara);
    const onda = new T.Mesh(gOnda, mb({ side: T.DoubleSide })); onda.position.y = -.33; g.add(som, base, alza, onda);
    return { p, g, som, base, alza, cubo, cara, onda, f: (i * .618) % 1, golpe: 0, el: et(p.corto || p.nombre, ''), v: new T.Vector3(x, y - .3, z + .85) }; });
  const porId = Object.fromEntries(F.map(f => [f.p.id, f]));
  const L = datos.conexiones.filter(x => porId[x.de] && porId[x.a]).map(x => { const a = porId[x.de].g.position.clone(), b = porId[x.a].g.position.clone(), igual = porId[x.de].p.planta === porId[x.a].p.planta, m = a.clone().lerp(b, .5);
    if (igual) m.y += .9 + a.distanceTo(b) * .12; else { a.y -= .3; b.y += .2; m.z += .8; }
    const cu = new T.QuadraticBezierCurve3(a, m, b), t = new T.Mesh(new T.TubeGeometry(cu, 28, .035, 6), mb()); mundo.add(t);
    const bolas = [0, .5].map(d => { const s = new T.Mesh(new T.SphereGeometry(.11, 12, 8), mb()); s.userData.d = d; mundo.add(s); return s; }); return { x, cu, t, bolas }; });

  // ---- Byte, el que toma el pulso
  const byte = { g: new T.Group(), de: null, a: F[0], k: 1, i: 0 }; mundo.add(byte.g);
  if (op.byte) (async () => { const { GLTFLoader } = await import('three/addons/loaders/GLTFLoader.js'); const o = (await new GLTFLoader().loadAsync(op.byte)).scene; o.scale.setScalar(1.8); byte.g.add(o); byte.o = o; byte.ojos = k => ['open', 'blink', 'happy', 'wink'].forEach(q => { const e = o.getObjectByName('Eyes_' + q); if (e) e.visible = q === k; }); byte.ojos('open'); caraByte(); sucio = true; })().catch(e => console.warn('Sin Byte:', e));
  const caraByte = () => { const { E } = ver(); byte.ojos?.(E.causas.length ? 'open' : 'happy'); };

  let W = 1, H = 1, barra = 0, zoom = 1, plAntes, meta = null; const v = new T.Vector3(), foco = new T.Vector3();
  // la distancia justa para que quepan las plantas a la vista, centradas
  const camP = cam.clone();
  function encuadrar(ya) { const { S } = ver(), dir = meta?.dir || cam.position.clone().sub(ctl.target).normalize(), ys = S.pl ? [Y[S.pl]] : Object.values(Y), pts = [];
    for (const y of ys) for (const x of [-1, 1]) for (const z of [-1, 1]) pts.push(new T.Vector3(x * (rep.ancho / 2 + .5), y - .3, z * (rep.fondo / 2 + .5)));
    pts.push(new T.Vector3(0, Math.max(...ys) + 1.6, -rep.fondo / 2));
    const f = new T.Vector3(0, ys.reduce((a, b) => a + b) / ys.length, 0); let D = 40; camP.copy(cam);
    for (let i = 0; i < 6; i++) { camP.position.copy(f).addScaledVector(dir, D); camP.lookAt(f); camP.updateMatrixWorld(); camP.updateProjectionMatrix();
      const q = pts.map(p => p.clone().project(camP)), X = q.map(p => p.x), Yy = q.map(p => p.y), ax = Math.max(...X), ix = Math.min(...X), ay = Math.max(...Yy), iy = Math.min(...Yy), t = Math.tan(cam.fov * Math.PI / 360) * D;
      f.addScaledVector(new T.Vector3().setFromMatrixColumn(camP.matrixWorld, 0), (ax + ix) / 2 * t * W / H).addScaledVector(new T.Vector3().setFromMatrixColumn(camP.matrixWorld, 1), (ay + iy) / 2 * t);
      D *= Math.max(ax - ix, ay - iy) / 2 / .93; }
    meta = { pos: f.clone().addScaledVector(dir, D * zoom), foco: f, dir };
    if (ya || quieto.matches) { cam.position.copy(meta.pos); ctl.target.copy(meta.foco); meta = null; } sucio = true; }
  function aplicar() { const { S, E } = ver(), cerca = new Set([S.sel]); if (S.sel) for (const x of datos.conexiones) { if (x.de === S.sel) cerca.add(x.a); if (x.a === S.sel) cerca.add(x.de); }
    const veo = pl => !S.pl || S.pl === pl, alarma = !!S.sim;
    for (const s of suelos) { s.m.visible = veo(s.pl); s.m.material.color.copy(C[s.c]); }
    for (const f of F) { const s = E.est[f.p.id].s; f.s = s; f.on = f.g.visible = veo(f.p.planta); f.op = S.sel ? (cerca.has(f.p.id) ? 1 : .18) : S.vis ? (S.vis.has(f.p.id) ? 1 : .1) : alarma && !E.est[f.p.id].por && s !== 'caida' ? .3 : 1;
      f.base.material.color.copy(C[s]); f.onda.material.color.copy(C[s]); f.cubo.material.color.copy(C.ficha); if (s === 'caida') f.cubo.material.color.lerp(C.caida, .45);
      for (const m of [f.cubo, f.base, f.cara]) m.material.opacity = f.op; f.som.material.opacity = f.op * .8;
      f.el.className = s === 'caida' || s === 'aviso' ? s : ''; f.pri = f.p.id === S.sel ? 0 : s === 'caida' ? 1 : cerca.has(f.p.id) ? 2 : s === 'aviso' ? 3 : 5; }
    for (const l of L) { const { x } = l, mal = E.est[x.de].por === x.a, sel = S.sel && (x.de === S.sel || x.a === S.sel);
      l.t.visible = veo(porId[x.de].p.planta) && veo(porId[x.a].p.planta) && (!x.base || mal || !!sel); l.mal = mal; l.vivo = l.t.visible && (mal || !!sel);
      l.t.material.color.copy(mal ? C.aviso : sel ? C.zona : C.linea); l.t.material.opacity = mal || sel ? .95 : S.sel || alarma || S.vis ? .06 : .3;
      for (const b of l.bolas) { b.visible = l.vivo && !quieto.matches; b.material.color.copy(mal ? C.caida : C.zona); } }
    if (plAntes !== S.pl) { const primera = plAntes === undefined; plAntes = S.pl; zoom = 1; meta = { dir: (S.pl ? new T.Vector3(0, 1.3, 1) : new T.Vector3(.1, .78, 1)).normalize() }; encuadrar(primera); }
    caraByte(); sucio = true; }
  function colores() { for (const k of ['viva', 'aviso', 'caida', 'abre', 'sinvig', 'apagada', 'escena', 'losa', 'zona', 'linea', 'ficha']) C[k] = css(k); mundo.background = C.escena; aplicar(); }
  function nombres() { const puestos = [], { S } = ver();
    const poner = (el, p, op, si, arr) => { v.copy(p).project(cam); const an = el.offsetWidth, al = el.offsetHeight, x = (v.x + 1) / 2 * W - (arr ? 0 : an / 2), y = (1 - v.y) / 2 * H - (arr ? al : 0), r = [x - 3, y, x + an + 3, y + al];
      const ok = si && x > 2 && x + an < W - 2 && y > 0 && y + al < H && !puestos.some(q => r[0] < q[2] && r[2] > q[0] && r[1] < q[3] && r[3] > q[1]); el.style.visibility = ok ? 'visible' : 'hidden'; if (ok) { puestos.push(r); el.style.transform = `translate(${x}px,${y}px)`; el.style.opacity = op; } };
    for (const o of [...F.map(f => ({ el: f.el, v: f.v, pri: f.pri, on: f.on && f.op > .3, op: f.op < 1 ? .75 : 1 })), ...rotulos.map(r => ({ el: r.el, v: r.v, pri: r.pri, on: !S.pl || S.pl === r.pl, op: 1, arr: r.arr }))].sort((a, b) => a.pri - b.pri)) poner(o.el, o.v, o.op, o.on, o.arr); }
  let antes = 0;
  function mover(t, dt) { const { S } = ver();
    if (meta) { const k = 1 - Math.exp(-dt * 6); cam.position.lerp(meta.pos, k); ctl.target.lerp(meta.foco, k); if (cam.position.distanceTo(meta.pos) < .03) meta = null; }
    ctl.update(dt);
    for (const f of F) { const late = f.s !== 'sinvig' && f.s !== 'apagada' && f.s !== 'caida' && !quieto.matches, k = (t / 3.4 + f.f) % 1; f.golpe = Math.max(0, f.golpe - dt * 1.6);
      f.onda.visible = late && f.op > .3 || f.s === 'caida'; f.onda.scale.setScalar(f.s === 'caida' ? 1.22 : 1 + k * .42 + f.golpe * .2); f.onda.material.opacity = f.op * (f.s === 'caida' ? 1 : (1 - k) ** 1.5 * .85);
      f.alza.position.y = late ? .1 * Math.exp(-k * 9) * Math.sin(Math.min(1, k * 12) * Math.PI / 2) + Math.sin(f.golpe * Math.PI) * .22 : f.s === 'caida' ? -.06 : 0; f.alza.rotation.z = f.s === 'caida' ? -.13 : 0; f.alza.rotation.x = f.s === 'caida' ? .08 : 0; }
    for (const l of L) if (l.vivo) for (const b of l.bolas) l.cu.getPoint(1 - ((t * .45 + b.userData.d) % 1), b.position);
    if (byte.o) { const vis = F.filter(f => f.on && f.op > .5), roto = S.sim && porId[S.sim]; let dest = (S.sel && porId[S.sel]) || (roto?.on ? roto : null);
      if (!dest && byte.k >= 1.35 && vis.length) dest = vis[byte.i = (byte.i + 5) % vis.length]; dest ||= byte.a;
      if (dest !== byte.a) { byte.de = byte.g.position.clone(); byte.a = dest; byte.k = 0; }
      const antesK = byte.k; byte.k += dt / 1.7; const k = Math.min(1, byte.k), s = k * k * (3 - 2 * k), al = 1, fin = v.copy(byte.a.g.position).add(foco.set(0.35, al, -.3));
      if (byte.de) { byte.g.position.lerpVectors(byte.de, fin, s); byte.g.position.y += Math.sin(s * Math.PI) * 1.1; } else byte.g.position.copy(fin);
      if (antesK < 1 && byte.k >= 1 && byte.a.s !== 'caida') byte.a.golpe = 1;
      byte.g.visible = !!byte.a.on; byte.g.position.y += Math.sin(t * 2.4) * .06; byte.o.rotation.set(0, Math.atan2(cam.position.x - byte.g.position.x, cam.position.z - byte.g.position.z), 0); } }
  function cuadro(t, dt) { mover(t, dt); R.render(mundo, cam); nombres(); sucio = false; }
  const medir = () => { W = caja.clientWidth; barra = caja.querySelector('.m-plantas').offsetHeight + 20; caja.style.setProperty('--barra', barra + 'px'); H = caja.clientHeight - barra; if (!W || !H) return; R.setSize(W, H, false); cam.aspect = W / H; cam.updateProjectionMatrix(); if (plAntes !== undefined) encuadrar(true); };
  const ro = new ResizeObserver(medir); ro.observe(caja); medir(); colores();
  const oscuro = matchMedia('(prefers-color-scheme:dark)'); oscuro.addEventListener('change', colores);
  let a = null, vista = true; new IntersectionObserver(e => { vista = e[0].isIntersecting; }).observe(caja); ctl.addEventListener('change', () => { sucio = true; }); ctl.addEventListener('start', () => { meta = null; });
  const bajo = e => { const c = R.domElement.getBoundingClientRect(), x = e.clientX - c.left, y = e.clientY - c.top; let m = null, d = 34; for (const f of F) if (f.on) { v.copy(f.g.position).project(cam); const k = Math.hypot((v.x + 1) / 2 * W - x, (1 - v.y) / 2 * H - y); if (k < d) { d = k; m = f; } } return m; };
  R.domElement.addEventListener('pointerdown', e => { a = [e.clientX, e.clientY]; });
  R.domElement.addEventListener('pointerup', e => { if (a && Math.hypot(e.clientX - a[0], e.clientY - a[1]) < 6) elegir(bajo(e)?.p.id || null); });
  R.domElement.addEventListener('pointermove', e => { if (e.pointerType === 'mouse' && !e.buttons) { const f = bajo(e); R.domElement.style.cursor = f ? 'pointer' : ''; R.domElement.title = f ? f.p.nombre : ''; } });
  if (!op.parado) R.setAnimationLoop(ms => { const t = ms / 1000, dt = Math.min(.05, t - antes); antes = t; if (vista && W && caja.clientWidth && !document.hidden && (!quieto.matches || sucio || meta)) cuadro(t, dt); });
  return { aplicar, cuadro, liberar() { R.setAnimationLoop(null); ro.disconnect(); oscuro.removeEventListener('change', colores); ctl.dispose(); mundo.traverse(o => { o.geometry?.dispose(); o.material?.map?.dispose(); o.material?.dispose(); }); R.dispose(); R.forceContextLoss(); }, zoom(k) { zoom = Math.min(1.5, Math.max(.45, zoom * k)); meta = null; encuadrar(); } };
}
function marco(T, l, r) { const h = l / 2, c = (s, h, r) => { s.moveTo(-h + r, -h); s.lineTo(h - r, -h); s.quadraticCurveTo(h, -h, h, -h + r); s.lineTo(h, h - r); s.quadraticCurveTo(h, h, h - r, h); s.lineTo(-h + r, h); s.quadraticCurveTo(-h, h, -h, h - r); s.lineTo(-h, -h + r); s.quadraticCurveTo(-h, -h, -h + r, -h); return s; }; const s = c(new T.Shape(), h, r); s.holes.push(c(new T.Path(), h - .07, r - .04)); return s; }
/** Dibujos sencillos para las piezas que no son apps. */
function simbolo(g, q) {
  g.lineWidth = 11; g.lineCap = g.lineJoin = 'round'; const l = (...p) => { g.beginPath(); p.forEach(([x, y], i) => i ? g.lineTo(x, y) : g.moveTo(x, y)); g.stroke(); }, c = (x, y, r, a = 0, b = 7) => { g.beginPath(); g.arc(x, y, r, a, b); g.stroke(); };
  const D = { puerta() { l([34, 108], [34, 20], [94, 20], [94, 108]); l([20, 108], [108, 108]); c(78, 66, 2); }, candado() { g.fillRect(28, 58, 72, 52); c(64, 56, 22, Math.PI, 2 * Math.PI); }, persona() { c(64, 42, 20); c(64, 112, 38, Math.PI, 2 * Math.PI); },
    flujo() { c(28, 64, 13); c(98, 32, 13); c(98, 96, 13); l([42, 58], [84, 38]); l([42, 70], [84, 90]); }, pulso() { l([12, 68], [38, 68], [50, 30], [70, 102], [84, 56], [92, 68], [116, 68]); }, casa() { l([18, 62], [64, 22], [110, 62]); l([32, 54], [32, 106], [96, 106], [96, 54]); },
    bd() { g.beginPath(); g.ellipse(64, 30, 40, 15, 0, 0, 7); g.stroke(); l([24, 30], [24, 98]); l([104, 30], [104, 98]); for (const y of [64, 98]) { g.beginPath(); g.ellipse(64, y, 40, 15, 0, 0, Math.PI); g.stroke(); } }, servidor() { for (const y of [18, 54, 90]) { g.strokeRect(18, y, 92, 24); c(36, y + 12, 1); } }, caja() { l([64, 14], [110, 38], [110, 90], [64, 114], [18, 90], [18, 38], [64, 14]); l([18, 38], [64, 62], [110, 38]); l([64, 62], [64, 114]); }, pagina() { g.strokeRect(16, 24, 96, 80); l([16, 48], [112, 48]); l([34, 74], [94, 74]); },
    copia() { g.strokeRect(22, 40, 60, 66); l([44, 22], [106, 22], [106, 88]); }, codigo() { l([42, 34], [14, 64], [42, 94]); l([86, 34], [114, 64], [86, 94]); l([72, 26], [56, 102]); }, mundo() { c(64, 64, 46); l([18, 64], [110, 64]); g.beginPath(); g.ellipse(64, 64, 20, 46, 0, 0, 7); g.stroke(); }, carta() { g.strokeRect(16, 32, 96, 66); l([18, 36], [64, 72], [110, 36]); }, nube() { g.beginPath(); g.arc(42, 76, 22, 1.6, 4.6); g.arc(66, 54, 26, 3.6, 5.9); g.arc(92, 78, 20, 4.8, 1.6); g.closePath(); g.stroke(); } };
  if (!D[q]) return false; D[q](); return true; }
