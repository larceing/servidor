// Une el mapa con los latidos de verdad: pide los datos cada 30 s mientras se está mirando.
import { montarMapa } from './mapa.js';
const CADA = 30000;
const letras = { v: 'viva', a: 'aviso', c: 'caida', p: 'abre', s: 'sinvig', '-': 'sinvig' };

async function pedir() {
  const r = await fetch('/ajustes/mapa/datos.json', { cache: 'no-store' });
  if (r.status === 404) throw new Error('Tu sesión ha caducado. Vuelve a cargar la página para entrar.');
  const d = await r.json();
  if (!r.ok) throw new Error(d.error);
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
      aviso.textContent = e instanceof TypeError ? 'No llego al servidor. Lo que ves puede ser viejo.' : e.message; aviso.classList.add('mal');
      if (!aviso.isConnected) caja.replaceChildren(aviso);
    }
  }
  const mira = () => !document.hidden && !caja.hidden;
  await tick();
  setInterval(() => { if (mira()) tick(); }, CADA);
  document.addEventListener('visibilitychange', () => { if (mira()) tick(); });
}
