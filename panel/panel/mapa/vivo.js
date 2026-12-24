// Une el mapa con los latidos de verdad: pide los datos cada 30 s mientras se está mirando.
import { montarMapa } from './mapa.js';
const CADA = 30000, ENTRAR = '/ajustes/entrar?next=/%23mapa';
const letras = { v: 'viva', a: 'aviso', c: 'caida', p: 'abre', s: 'sinvig', o: 'apagada', '-': 'sinvig' };

async function pedir() {
  const r = await fetch('/ajustes/mapa/datos.json', { cache: 'no-store' });
  if (r.status === 401 || r.status === 404) throw Object.assign(new Error('Tu sesión ha caducado. '), { entrar: true });
  const d = await r.json();
  if (!r.ok) throw new Error(d.error);
  sessionStorage.removeItem('mapa-entrar');
  for (const p of d.piezas) p.historia = [...(p.latidos || '')].map(l => letras[l]);
  return d;
}

export async function arrancar(caja) {
  let mapa = null;
  const aviso = document.createElement('p'); aviso.className = 'm-vivo'; aviso.setAttribute('role', 'status');
  const raiz = () => { const x = document.createElement('div'); caja.replaceChildren(aviso, x); return x; };
  async function tick() {
    try {
      const d = await pedir(), hora = new Date(d.fecha).toLocaleString('es', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
      aviso.textContent = [d.viejo ? `Sin latidos nuevos desde el ${hora}. No se sabe cómo está nada desde entonces.` : `Último latido: ${hora}. Se comprueba cada minuto.`, d.nota].filter(Boolean).join(' ');
      aviso.classList.toggle('mal', !!(d.viejo || d.nota));
      if (!mapa?.poner(d)) { mapa?.liberar(); mapa = await montarMapa(raiz(), d, { byte: '/ajustes/mapa/byte.glb' }); }
    } catch (e) {
      // la primera vez se entra solo (Keycloak no pide nada si su sesión sigue abierta); si ya se estaba mirando, se avisa
      if (e.entrar && !mapa && !sessionStorage.getItem('mapa-entrar')) { sessionStorage.setItem('mapa-entrar', '1'); location.assign(ENTRAR); return; }
      if (e.entrar && mapa) { mapa.liberar(); mapa = null; caja.replaceChildren(aviso); }   // sin permiso no se queda nada a la vista
      aviso.textContent = e instanceof TypeError ? 'No llego al servidor. Lo que ves puede ser viejo.' : e.message; aviso.classList.add('mal');
      if (e.entrar) { const a = document.createElement('a'); a.href = ENTRAR; a.textContent = 'Volver a entrar'; aviso.append(a); }
      if (!aviso.isConnected) caja.replaceChildren(aviso);
    }
  }
  const mira = () => !document.hidden && !caja.hidden;
  await tick();
  setInterval(() => { if (mira()) tick(); }, CADA);
  document.addEventListener('visibilitychange', () => { if (mira()) tick(); });
}
