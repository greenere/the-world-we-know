import '@fontsource/eb-garamond/400.css';
import '@fontsource/eb-garamond/400-italic.css';
import '@fontsource/eb-garamond/500.css';
import '@fontsource/eb-garamond/600.css';
import '@fontsource/im-fell-english/400.css';
import '@fontsource/im-fell-english/400-italic.css';
import '@fontsource/im-fell-english-sc/400.css';
import '@fontsource/noto-serif-sc/400.css';
import '@fontsource/noto-serif-sc/600.css';
import 'maplibre-gl/dist/maplibre-gl.css';
import './styles.css';

import {MapboxOverlay} from '@deck.gl/mapbox';
import {type IControl, type Map as MlMap, type MapLayerMouseEvent, Marker} from 'maplibre-gl';
import type {AppData} from './data';
import {bookShelf, homeAt, loadBooks, loadData, loadZh} from './data';
import {getLang, initialLang, isZh, type Lang, rememberLang, setLang, t, tx} from './i18n';
import {type Air, airOf, airTune, ensembleFor, fallbackOf, homeOf, type Land, landAt, landTradition, styleFor, traditionFor, type Tradition} from './audio/choose';
import {type Hearing, Music} from './audio/music';
import {FogField, fogAmount} from './fog/field';
import {buildGrid, cellAt, type Grid} from './fog/grid';
import type {FogLayerUniforms} from './fog/layer';
import type {JourneyGeo} from './journey-geo';
import {atYear, buildJourneyGeo, currentStopIndex, km, legDuration, progressForYear, span, stepCount, travelled, yearAt} from './journey-geo';
import {createMap, riverFilter} from './map/basemap';
import {type CityView, cityStatus, clampLat, inventionKnown, type InventionView, type LivingPoint, OverlayModel, type RouteView, type Traveller} from './map/overlay';
import {WideningFrame} from './map/widen';
import {Capture, captureOptions} from './capture';
import {Sight} from './sight';
import {DEFAULT_STATE, isListPanel, type ListPanel, readUrl, type Shelf, SHELVES, type State, Store, writeUrl} from './state';
import {formatRange, formatYear, PRESENT, START, yearOf} from './time';
import type {Living, SearchEntry, VpId} from './types';
import {About} from './ui/about';
import {Settings} from './ui/settings';
import {Cards, type JourneyAt, levelName} from './ui/cards';
import {JourneyCard} from './ui/journey-card';
import {hexToRgb, mixHex, rgb01} from './ui/color';
import {h} from './ui/dom';
import {sealSvg} from './ui/icons';
import {Inset} from './ui/inset';
import {JourneyPanel} from './ui/journey-panel';
import {Search} from './ui/search';
import {momentsFor, scaleFor, Timeline} from './ui/timeline';
import {TopBar} from './ui/topbar';

const PAPER_FOG = '#efe7d3';
/** A year on the timeline's scale. */
const clampYear = (y: number) => Math.max(START, Math.min(PRESENT, Math.round(y)));
const PICKABLE = ['others', 'routes', 'living-points', 'inventions', 'inventions-globe', 'cities', 'cities-globe', 'journey-stops'];
const EDGE = '#8a6a43';
const HIGHLIGHT = '#9b2f20';
/** Seconds to play the whole timeline at 1×. */
const PLAY_SECONDS = 150;
/** Seconds a journey is given on screen while the timeline plays through it, at journey pace 1×: about two for a
 * voyage of months, four for one of years, at most twelve for a migration of centuries. */
const journeySeconds = (years: number) => Math.min(12, 2 + 1.2 * Math.log2(1 + years));
/** Real seconds over which playback eases between paces, and in which it slows ahead of a journey's start. */
const EASE_SECONDS = 0.6;
/** Years a finished journey's trail lingers during playback. */
const FADE_YEARS = 0.4;
/** Contemporaries closer than this to the followed traveller are named on the map. */
const NEAR_KM = 1500;

/**
 * The Chinese font comes in many small slices, fetched only for characters in use. The map's labels are drawn
 * into a texture once, so every character they can show must be loaded first, or it would be drawn blank.
 */
async function zhFontsReady(chars: string) {
  const sample = `我们所知的世界欧洲中国伊斯兰波利尼西亚人类地图旅程发明年公元前${chars}`;
  await Promise.race([
    Promise.all(['16px "Noto Serif SC"', '600 16px "Noto Serif SC"'].map(f => document.fonts.load(f, sample))),
    new Promise(r => setTimeout(r, 6000)),
  ]);
}

async function fontsReady() {
  const wanted = ['16px "IM Fell English"', 'italic 16px "IM Fell English"', '16px "IM Fell English SC"', '16px "EB Garamond"'];
  await Promise.race([Promise.all(wanted.map(f => document.fonts.load(f))), new Promise(r => setTimeout(r, 2500))]);
}

function placeAt(g: JourneyGeo, progress: number): string {
  const k = currentStopIndex(g, progress);
  const id = g.journey.id;
  const at = tx.stop(id, k, 'place', g.stops[k].stop.place ?? '');
  const next = g.stops[k + 1]?.stop.place;
  return progress - k > 0.15 && next ? t('bound for {place}', {place: tx.stop(id, k + 1, 'place', next)}) : t('at {place}', {place: at});
}

/** How a journey's music follows the traveller: the source that has prevailed over the last MUSIC_WINDOW
 * seconds (with at least MUSIC_SHARE of them) takes over once the playing one has had MUSIC_STAY seconds. */
const MUSIC_WINDOW = 12;
const MUSIC_SHARE = 0.6;
const MUSIC_STAY = 20;

/** Where a journey's music comes from, as `hearing` decides it. */
interface MusicPick {
  tradition: Tradition;
  vp: VpId | null;
  air: Air | null;
  hush: boolean;
  why: string;
}

/** How much faster a tense stop's music goes: slightly. */
const TENSE_TEMPO = 1.05;

class App {
  store: Store;
  field: FogField;
  map: MlMap;
  overlay: MapboxOverlay;
  model: OverlayModel;
  geoCache = new Map<string, JourneyGeo>();
  seals: Marker[] = [];
  ui: {
    top: TopBar;
    timeline: Timeline;
    cards: Cards;
    journeyCard: JourneyCard;
    journey: JourneyPanel;
    search: Search;
    inset: Inset;
    about: About;
    settings: Settings;
  };
  tip: HTMLElement;
  private labelCanvas: HTMLCanvasElement;
  private fogKey = '';
  private tau = 0.3;
  private needsLayers = true;
  private last = performance.now();
  private travelTarget: number | null = null;
  /** A journey opened from the journey list goes back to that list when it is closed. */
  /** The list a journey was opened from, to return to when it closes. */
  private backToList: ListPanel | null = null;
  /** The list each face of the left panel last showed, so switching faces brings it back. */
  private lastShelf: Record<ListPanel, Shelf> = {journeys: 'journeys', discoveries: 'inventions'};
  private dwell = 0;
  private sightCache = new Map<string, Sight>();
  /** Follow camera: paused while the reader drags the map, resumed when the traveller moves. */
  private followPaused = false;
  /** The journey was paused because a card opened while it played; closing that card carries on. */
  private heldForCard = false;
  /** Until when our own camera flight runs; per-frame following waits for it. */
  private flightUntil = 0;
  private urlTimer = 0;
  private uiNodes: HTMLElement[] = [];
  private highlightFor: number | null = null;
  /** The year the rivers and lakes are filtered for: those that moved show the course or shore of their time. */
  private riverYear = NaN;
  private highlightMask: Uint8Array | null = null;
  /** The auto camera on the timeline: frames what the viewpoint knows and widens with it. */
  private widen: WideningFrame;
  /** The music follows how much of the world is known and whether time is running. Off until asked for. */
  private music = new Music(() => this.hearing());
  private travellerKey = '';
  private travellerAt: [number, number] | null = null;
  /** Capture mode (?capture=1): the map alone, framed for a video and played by the capture itself. */
  capture: Capture | null = null;

  /**
   * What the music should play now. A tradition picked in the settings, or, while following a journey, the
   * music of the land the traveller is passing through (their own at sea), or else the viewpoint's in this year.
   */
  private hearing(): Hearing & {why: string} {
    const s = this.store.state;
    const sc = this.data.soundscapes;
    const geo = this.geo(s.journey);
    let tradition: Tradition;
    let vp: VpId | null = s.vps[0];
    let why: string;
    let year = s.year;
    let only: string | null = null;
    // A region's air (or the empty sea's or ice's), played by the traveller's own tradition; hushed where empty.
    let air: Air | null = null;
    let hush = false;
    if (this.music.audition) {
      tradition = sc.traditions.find(x => x.id === this.music.audition) ?? fallbackOf(sc);
      vp = homeOf(sc, tradition.id);
      why = t('Chosen in the settings');
      // One piece chosen: heard as in its own age, whatever year the map shows.
      const tune = this.music.auditionPiece ? tradition.tunes?.find(x => x.id === this.music.auditionPiece) : undefined;
      if (tune) {
        only = tune.id;
        // A theme chosen to hear becomes the one the map plays for this tradition, until another is chosen.
        if (tune.theme) this.music.choose(tradition.id, tune.theme);
        year = tune.from ?? (tune.until !== undefined ? tune.until - 1 : s.year);
      }
    } else if (geo) {
      const key = `${geo.journey.id}|${s.progress.toFixed(2)}`;
      if (key !== this.travellerKey) {
        this.travellerKey = key;
        this.travellerAt = travelled(geo, s.progress).pos;
      }
      const pos = this.travellerAt;
      const j = geo.journey;
      const who = (j.traveler && tx.journey(j.id, 'traveler', j.traveler)) || tx.journey(j.id, 'name', j.name);
      // Far from anyone: the sea's or the ice's air. In a land with its own people's music: theirs. In a land
      // whose music the atlas has no tradition for: its air. Each air is played by the traveller's own musicians.
      const empty = pos ? this.emptyAt(pos[0], pos[1], s.year) : null;
      let land = pos && !empty ? landAt(sc, this.data, this.grid, pos[0], pos[1], s.year) : null;
      let at = pos ? this.regionAt(pos[0], pos[1]) : undefined;
      const own = (j.music && sc.traditions.find(x => x.id === j.music)) || traditionFor(sc, j.viewpoint, s.year);
      const ownVp = (j.music && homeOf(sc, j.music)) || j.viewpoint;
      air = empty ? sc.airs?.find(a => a.empty === empty) ?? null : land ? null : airOf(sc, at);
      if (pos && !empty && !land && !air) {
        // Offshore, but near people: the music of the nearest land that has some.
        const near = this.musicNear(pos[0], pos[1], s.year);
        land = near?.land ?? null;
        air = near?.air ?? null;
        if (near?.region) at = near.region;
        // Still at sea with no one's music in reach: the sea's air, at its full voice.
        if (!land && !air && this.regionAt(pos[0], pos[1])?.surface === 'sea') air = sc.airs?.find(a => a.empty === 'sea') ?? null;
      }
      if (air && !own.tunes?.length) air = null;
      if (air) {
        vp = ownVp;
        tradition = own;
        hush = !!empty;
        why = empty
          ? t('With {who}, far from any people', {who})
          : air.empty
            ? t('With {who}, at sea', {who})
            : t('With {who}, in {place}: its song, as their own musicians would play it', {who, place: tx.region(at!.id, at!.name)});
      } else {
        vp = land ? land.vp : ownVp;
        tradition = land ? landTradition(sc, land, s.year) : own;
        const region = land ? this.data.regionById.get(land.region) : undefined;
        why = region ? t('With {who}, in {place}', {who, place: tx.region(region.id, region.name)}) : t('With {who}', {who});
      }
      // The music follows the traveller slowly: a new source has to hold for a while before it is heard, and
      // once heard it stays for about a verse, so a coast or an island passed in a moment does not interrupt.
      ({tradition, vp, air, hush, why} = this.settle(j.id, {tradition, vp, air, hush, why}));
    } else if (s.vps[0] === 'humanity') {
      // Humanity has no music of its own: it hears the land at the centre of the map, or the nearest one.
      const land = this.landNearCentre(s.year);
      if (land) this.humanityLand = land;
      const heard = land ?? this.humanityLand;
      vp = heard ? heard.vp : 'greece';
      tradition = heard ? landTradition(sc, heard, s.year) : traditionFor(sc, 'greece', s.year);
      const region = heard ? this.data.regionById.get(heard.region) : undefined;
      why = region ? t('Humanity, in {place}', {place: tx.region(region.id, region.name)}) : t('{vp} in {year}', {vp: tx.viewpoint(s.vps[0], 'name', this.data.vp[s.vps[0]].name), year: formatYear(yearOf(s.year))});
    } else {
      tradition = traditionFor(sc, s.vps[0], s.year);
      why = t('{vp} in {year}', {vp: tx.viewpoint(s.vps[0], 'name', this.data.vp[s.vps[0]].name), year: formatYear(yearOf(s.year))});
    }
    const {style, voices} = styleFor(tradition, this.data, vp, year);
    const ens = ensembleFor(tradition, this.data, vp, year);
    if (only) ens.tunes = (tradition.tunes ?? []).filter(x => x.id === only);
    // A stop's scene colours the music while the traveller nears it, stays and sets out again.
    const mood = geo && !this.music.audition ? this.moodAt(geo, s.progress) : undefined;
    if (mood === 'solemn' && ens.ensemble) ens.ensemble = ens.ensemble.filter(m => !m.drum && m.sample !== 'timpani' && m.sample !== 'taiko');
    if (air) ens.tunes = [{...airTune(air, tradition, year), name: tx.tune(air.id, 'name', air.name), about: tx.tune(air.id, 'about', air.about)}];
    // A piece chosen to hear plays as if time were running, so it is heard whole.
    const moving = s.playing || this.travelTarget !== null || !!only;
    const prefer = air ? air.id : only ? undefined : this.music.themeFor(tradition.id, tradition.themes);
    return {known: only ? Math.max(0.6, this.knownShare()) : this.knownShare(), moving, style, voices, ...ens, year, prefer, why, hush, mood, tempo: mood === 'tense' ? TENSE_TEMPO : undefined};
  }

  private settled: {journey: string; key: string; at: number; pick: MusicPick} | null = null;
  /** What the traveller's place has called for lately: the source, from when, until the next sample. */
  private lately: {key: string; t: number; pick: MusicPick}[] = [];

  /**
   * Where a journey's music comes from, changed only when a new source has prevailed over the last
   * MUSIC_WINDOW seconds (at least MUSIC_SHARE of it) and the old one has played for MUSIC_STAY; sooner if the
   * old one has not been called for at all in that time. Any journey, long or short: it is measured in
   * seconds heard, not in stops or kilometres. Another journey changes it at once.
   */
  private settle(journey: string, pick: MusicPick): MusicPick {
    const now = performance.now() / 1000;
    const key = `${pick.tradition.id}|${pick.air?.id ?? ''}|${pick.hush}`;
    const c = this.settled;
    if (!c || c.journey !== journey || now < c.at) {
      this.settled = {journey, key, at: now, pick};
      this.lately = [{key, t: now, pick}];
      return pick;
    }
    this.lately.push({key, t: now, pick});
    while (this.lately.length > 1 && this.lately[1].t <= now - MUSIC_WINDOW) this.lately.shift();
    if (key === c.key) c.pick = pick; // the same source; keep its newest wording
    // Each source's share of the window: each sample lasts until the next.
    const share = new Map<string, number>();
    const span = Math.max(1e-3, now - Math.max(this.lately[0].t, now - MUSIC_WINDOW));
    for (let i = 0; i < this.lately.length; i++) {
      const a = Math.max(this.lately[i].t, now - MUSIC_WINDOW);
      const b = i + 1 < this.lately.length ? this.lately[i + 1].t : now;
      if (b > a) share.set(this.lately[i].key, (share.get(this.lately[i].key) ?? 0) + (b - a) / span);
    }
    let best = c.key;
    for (const [k, v] of share) if (v > (share.get(best) ?? 0)) best = k;
    const played = now - c.at;
    const gone = !share.get(c.key) && played >= MUSIC_WINDOW;
    if (best !== c.key && (gone || (played >= MUSIC_STAY && (share.get(best) ?? 0) >= MUSIC_SHARE))) {
      const latest = [...this.lately].reverse().find(x => x.key === best)!;
      this.settled = {journey, key: best, at: now, pick: latest.pick};
    }
    return this.settled!.pick;
  }

  /** The mood of the stop the traveller is at, or nearing, or has just left. */
  private moodAt(geo: JourneyGeo, progress: number): 'solemn' | 'tense' | undefined {
    const k = Math.round(progress);
    return Math.abs(progress - k) <= 0.4 ? geo.stops[k]?.stop.mood : undefined;
  }

  /** Within about three hundred kilometres of a point, the nearest land whose people's music the atlas has, or
   * whose air it has. */
  private musicNear(lon: number, lat: number, year: number) {
    const sc = this.data.soundscapes;
    const k = Math.max(0.3, Math.cos((lat * Math.PI) / 180));
    for (const r of [0.5, 1, 1.5, 2, 2.5, 3]) {
      for (let i = 0; i < 12; i++) {
        const x = lon + (r * Math.cos((i / 6) * Math.PI)) / k;
        const y = lat + r * Math.sin((i / 6) * Math.PI);
        if (Math.abs(y) > 85) continue;
        const land = landAt(sc, this.data, this.grid, ((x + 540) % 360) - 180, y, year);
        if (land) return {land, region: this.data.regionById.get(land.region)};
        const region = this.regionAt(x, y);
        const air = airOf(sc, region);
        if (air) return {air, region};
      }
    }
    return null;
  }

  /** The region a point lies in (a sea's, at sea). */
  private regionAt(lon: number, lat: number) {
    const c = cellAt(this.grid, Math.max(-85, Math.min(85, lat)), ((lon + 540) % 360) - 180);
    return c < 0 ? undefined : this.data.regions[this.grid.region[c]];
  }

  private emptyKey = '';
  private emptyWas: 'sea' | 'ice' | null = null;

  /** Whether a point is far from anyone, as the Humanity view has it in that year: no one living on it or
   * within about two hundred kilometres. Then it is the ice (polar seas, and empty lands beyond 50°) or the sea. */
  private emptyAt(lon: number, lat: number, year: number): 'sea' | 'ice' | null {
    const key = `${lon.toFixed(1)}|${lat.toFixed(1)}|${Math.floor(year)}`;
    if (key === this.emptyKey) return this.emptyWas;
    this.emptyKey = key;
    const {grid} = this;
    const {level} = this.field.levelsFor('humanity', year);
    const peopled = (x: number, y: number) => {
      if (Math.abs(y) > 85) return false;
      const c = cellAt(grid, y, ((x + 540) % 360) - 180);
      // Small islands lie in cells the grid counts as sea; the Humanity view still has them inhabited.
      return c >= 0 && level[c] >= 5;
    };
    const k = Math.max(0.3, Math.cos((lat * Math.PI) / 180));
    let near = peopled(lon, lat);
    for (const r of [1, 2]) for (let i = 0; i < 8 && !near; i++) near = peopled(lon + (r * Math.cos((i / 4) * Math.PI)) / k, lat + r * Math.sin((i / 4) * Math.PI));
    if (near) return (this.emptyWas = null);
    const c = cellAt(grid, Math.max(-85, Math.min(85, lat)), ((lon + 540) % 360) - 180);
    const onLand = c >= 0 && grid.land[c] === 1;
    return (this.emptyWas = Math.abs(lat) >= (onLand ? 50 : 60) ? 'ice' : 'sea');
  }
  /** The last land the Humanity view heard, kept while the map looks at open sea. */
  private humanityLand: Land | null = null;

  /** Whose music belongs to the land at the centre of the map, or else the nearest land that has some. */
  private landNearCentre(year: number): Land | null {
    const sc = this.data.soundscapes;
    const c = this.map.getCenter();
    const at = (lon: number, lat: number) => (Math.abs(lat) > 85 ? null : landAt(sc, this.data, this.grid, ((lon + 540) % 360) - 180, lat, year));
    const here = at(c.lng, c.lat);
    if (here) return here;
    for (const r of [3, 6, 10, 16, 25]) {
      for (let k = 0; k < 12; k++) {
        const a = (k / 12) * 2 * Math.PI;
        const found = at(c.lng + (r * Math.cos(a)) / Math.max(0.3, Math.cos((c.lat * Math.PI) / 180)), c.lat + r * Math.sin(a));
        if (found) return found;
      }
    }
    return null;
  }

  private knownKey = '';
  private known = 0;

  /** How much of the world the viewpoints on show know, 0–1: the share of the map their fog has left. */
  private knownShare(): number {
    const {vps, year} = this.store.state;
    const key = `${vps.join()}|${Math.round(year / 2)}`;
    if (key === this.knownKey) return this.known;
    const {grid} = this;
    let clear = 0;
    for (const vp of vps) {
      const {level} = this.field.levelsFor(vp, year);
      for (let c = 0; c < grid.count; c++) clear += 1 - fogAmount(level[c], grid.land[c] === 1, grid.coastal[c] === 1);
    }
    this.knownKey = key;
    return (this.known = clear / (grid.count * vps.length));
  }

  /** A region and every region inside it, by index: so Africa outlines the whole continent. */
  private regionMask(id: string): Uint8Array {
    const mask = new Uint8Array(this.data.regions.length);
    this.data.regions.forEach((r, i) => {
      if (r.id === id || r.within?.includes(id)) mask[i] = 1;
    });
    return mask;
  }

  constructor(
    private data: AppData,
    private grid: Grid,
  ) {
    this.field = new FogField(grid, data.fog);
    this.store = new Store(this.initialState(), (n, p) => this.normalize(n, p));
    const s = this.store.state;
    const home = homeAt(data.vp[s.vps[0]], s.year);
    this.map = createMap(document.getElementById('map')!, [home.lon, Math.max(-50, Math.min(55, home.lat - 6))], initialZoom(), s.globe);
    this.overlay = new MapboxOverlay({interleaved: false, layers: []});
    this.map.addControl(this.overlay as unknown as IControl);
    this.model = new OverlayModel({data, grid, field: this.field, map: this.map});
    this.widen = new WideningFrame(grid, this.field, this.map);
    if (captureOptions()) {
      // A video frames the known world close and widens only as it reaches the edge.
      this.widen.fillTo = 0.78;
      this.widen.outgrown = 0.97;
    }

    this.ui = this.buildUi();
    const co = captureOptions();
    if (co) {
      this.capture = new Capture({data, store: this.store, geo: id => this.geo(id), playSeconds: PLAY_SECONDS, hearing: () => this.hearing()}, co);
      // A video's own choice of theme, not saved as the reader's setting.
      this.music.mood = co.mood ?? 'auto';
      for (const n of this.uiNodes) n.style.display = 'none';
      // The timeline's moments are told in the capture's own caption.
      const timeline = this.ui.timeline;
      const show = timeline.showCaption.bind(timeline);
      timeline.showCaption = (text, color) => {
        show(text, color);
        this.capture?.caption(text, color);
      };
    }
    // The music button in the top bar and the settings both show the music's state.
    this.music.onChange = () => {
      this.ui.top.showMusic();
      this.ui.settings.refresh();
    };
    this.tip = h('div.hover-tip');
    this.labelCanvas = h('canvas.label-canvas', {'aria-hidden': 'true'});
    document.getElementById('map')!.after(this.labelCanvas);
    document.getElementById('app')!.append(this.tip);

    this.store.subscribe((n, p) => this.onChange(n, p));
    this.bindMap();
    this.bindKeys();
    this.onChange(this.store.state, {...this.store.state, vps: [], year: NaN});
    this.field.snap();
    this.applyStartLinks();
    requestAnimationFrame(t => this.frame(t));
  }

  /** The panels around the map. Built again when the language changes; the map itself stays. */
  private buildUi(): App['ui'] {
    const data = this.data;
    const actions = {
      openRegion: (id: string) => this.openRegion(id, true),
      openJourney: (id: string, at?: JourneyAt) => this.openJourneyAt(id, at),
      openInvention: (id: string) => this.openInvention(id),
      openBook: (id: string) => void this.openBook(id),
      showRegionAs: (vp: VpId | '*', region: string, year: number) => this.showRegionAs(vp, region, year),
      openLiving: (id: string, year?: number) => this.openLiving(id, year),
      pickArrival: (i: number) => this.pickArrival(i),
      openCity: (id: string, fly = false) => this.openCity(id, fly),
      landmarkNeighbors: (id: string) => this.ui.journey.landmarkNeighbors(id),
      openLandmark: (id: string) => this.ui.journey.openLandmark(id),
      flyTo: (lng: number, lat: number, zoom?: number) => this.map.flyTo({center: [lng, lat], zoom: zoom ?? this.map.getZoom()}),
    };
    const ui: App['ui'] = {
      top: new TopBar(data, this.store, () => this.setLanguage(isZh() ? 'en' : 'zh'), this.music),
      timeline: new Timeline(data, this.store, d => this.step(d), id => this.openInvention(id), id => this.ui.journey.openEra(id), id => this.startJourney(id)),
      cards: new Cards(data, this.store, this.field, actions),
      journey: new JourneyPanel(data, this.store, this.field, {
        start: id => this.startJourney(id),
        openInvention: id => this.openInvention(id),
        openBook: id => void this.openBook(id),
        openLiving: id => this.openLiving(id),
        openCity: id => this.openCity(id, true),
      }),
      journeyCard: new JourneyCard(
        data,
        this.store,
        {
          step: d => this.step(d),
          close: () => this.closeJourney(),
          recenter: () => {
            this.followPaused = false;
            const g = this.geo(this.store.state.journey);
            if (g) this.followCamera(this.store.state, g, true);
          },
          switchTo: (id, year) => this.startJourney(id, year),
          openCity: id => this.openCity(id, true),
          openRegion: id => this.openRegion(id, true),
          unfold: () => ui.cards.close(),
          showSketch: i => {
            this.travelTarget = null;
            this.store.set({progress: i, playing: false, details: false, city: null, region: null, regionCell: null, invention: null, book: null, living: null});
          },
          jumpTo: year => {
            const g = this.geo(this.store.state.journey);
            if (!g) return;
            this.travelTarget = null;
            this.store.set({progress: progressForYear(g, year, false), playing: false});
          },
        },
        (j, shown) => ui.cards.scenePlate(j, shown),
      ),
      search: new Search(data, this.store, e => this.choose(e)),
      inset: new Inset(data),
      about: new About(data, this.store),
      settings: new Settings(data, this.store, this.music, {
        openLiving: id => this.openLiving(id),
        openCity: id => this.openCity(id, true),
      }),
    };
    this.uiNodes = [
      ui.top.el,
      ui.journey.el,
      // The cards on the right: the journey being followed, and under it whatever was opened on the map.
      h('div.card-stack', ui.journeyCard.el, ui.cards.el),
      h('div.bottom-right', ui.inset.el),
      ui.timeline.el,
      ui.search.el,
      ui.about.el,
      ui.settings.el,
    ];
    document.getElementById('app')!.prepend(...this.uiNodes);
    return ui;
  }

  /** Switch the interface and the map's labels between English and Chinese, keeping everything else. */
  async setLanguage(l: Lang) {
    if (l === getLang()) return;
    const content = l === 'zh' ? await loadZh(this.data) : null;
    if (l === 'zh' && !content) return;
    if (l === 'zh') await zhFontsReady(content!.chars);
    setLang(l, content);
    rememberLang(l);
    for (const n of this.uiNodes) n.remove();
    this.ui = this.buildUi();
    this.model.relabel();
    const s = this.store.state;
    this.onChange(s, {...s, vps: [], year: NaN});
    this.needsLayers = true;
  }

  // ── State ────────────────────────────────────────────────────────────────

  private initialState(): State {
    const url = readUrl();
    const s: State = {...DEFAULT_STATE, ...url};
    if (s.journey && !this.data.journeyById.has(s.journey)) s.journey = null;
    if (s.city && !this.data.cityById.has(s.city)) s.city = null;
    if (s.region && !this.data.regionById.has(s.region)) s.region = null;
    if (s.invention && !this.data.inventionById.has(s.invention)) s.invention = null;
    if (s.invention && url.year === undefined && !s.journey) s.year = this.data.inventionById.get(s.invention)!.mid;
    // A book is known from its source until the shelf loads; a work opens at the year it was written.
    const book = s.book ? this.data.sources[s.book] : undefined;
    if (s.book && book?.kind !== 'work' && book?.kind !== 'study') s.book = null;
    if (s.book && book?.kind === 'work' && book.year !== undefined && url.year === undefined && !s.journey) s.year = clampYear(book.year);
    if (s.living && !this.data.livingById.has(s.living)) s.living = null;
    if (s.living && url.year === undefined && !s.journey) s.year = this.livingYear(this.data.livingById.get(s.living)!, s.vps[0]);
    if (s.journey) {
      const g = this.geo(s.journey)!;
      if (!url.vps) s.vps = [g.journey.viewpoint];
      s.compare = false;
      s.progress = Math.min(stepCount(g) - 1, (url.stop ?? 1) - 1);
      s.year = yearAt(g, s.progress);
      if (g.journey.globe && url.globe === undefined) s.globe = true;
    }
    if (s.region) s.regionCell = this.labelCell(s.region);
    if (captureOptions()) {
      s.playing = false;
      s.panel = 'none';
      // A journey shows its whole route unless asked to follow (view=follow): a video needs the map around it.
      if (s.journey) s.follow = new URLSearchParams(location.search).get('view') === 'follow';
      else if (new URLSearchParams(location.search).get('camera') !== 'free') s.autoCamera = true;
    }
    return s;
  }

  private normalize(n: State, p: State): State {
    // Each face of the left panel shows one of its own lists: the last one it showed.
    if (isListPanel(n.panel)) {
      const own: readonly Shelf[] = SHELVES[n.panel];
      if (!own.includes(n.shelf)) n.shelf = this.lastShelf[n.panel];
      this.lastShelf[n.panel] = n.shelf;
    }
    // One card at a time: an invention, a book, a plant or animal, a city or a region.
    if (n.invention && n.invention !== p.invention) {
      n.city = null;
      n.region = null;
      n.regionCell = null;
      n.book = null;
      n.living = null;
    } else if (n.book && n.book !== p.book) {
      n.city = null;
      n.region = null;
      n.regionCell = null;
      n.invention = null;
      n.living = null;
    } else if (n.living && n.living !== p.living) {
      n.city = null;
      n.region = null;
      n.regionCell = null;
      n.invention = null;
      n.book = null;
    } else if ((n.city && n.city !== p.city) || (n.region && n.region !== p.region)) {
      n.invention = null;
      n.book = null;
      n.living = null;
    }
    // A place picked on one plant or animal's way means nothing for another.
    if (n.living !== p.living) n.arrival = null;
    if (n.journey) {
      const g = this.geo(n.journey)!;
      const max = stepCount(g) - 1;
      if (n.progress !== p.progress || n.journey !== p.journey) {
        n.progress = Math.max(0, Math.min(max, n.progress));
        n.year = yearAt(g, n.progress);
      } else if (n.year !== p.year) {
        n.progress = progressForYear(g, n.year);
      }
    }
    if (!n.compare && n.vps.length > 1) n.vps = [n.vps[0]];
    const sc = scaleFor(n);
    n.year = Math.max(sc.min, Math.min(sc.max, n.year));
    return n;
  }

  geo(id: string | null): JourneyGeo | null {
    if (!id) return null;
    let g = this.geoCache.get(id);
    if (!g) {
      const j = this.data.journeyById.get(id);
      if (!j) return null;
      g = buildJourneyGeo(j);
      this.geoCache.set(id, g);
    }
    return g;
  }

  private onChange(s: State, p: State) {
    const geo = this.geo(s.journey);
    this.holdForReading(s, p);
    this.ui.top.update(s);
    this.ui.timeline.update(s, geo);
    // The journey card first: it measures itself to fold, before the card opening below takes room from it.
    this.ui.journeyCard.update(s, geo, !!(s.city || s.region || s.invention || s.book || s.living));
    this.ui.cards.update(s);
    this.ui.journey.update(s);
    this.ui.search.update(s);
    this.ui.about.update(s);
    this.ui.settings.update(s);
    this.ui.inset.update(s, geo, performance.now());
    document.documentElement.style.setProperty('--vp', this.data.vp[s.vps[0]].color);
    document.body.classList.toggle('has-journey', !!s.journey || isListPanel(s.panel));

    if (s.vps.join() !== p.vps.join()) {
      this.tau = 0.5;
      this.updateSeals(s);
      if (!s.journey && p.vps.length && s.vps.length === 1 && !s.compare) this.ensureHomeVisible(s);
    } else if (s.scrubbing) {
      this.tau = 0.1;
    } else {
      this.tau = s.playing ? 0.22 : 0.3;
    }
    if (homeAt(this.data.vp[s.vps[0]], s.year) !== homeAt(this.data.vp[s.vps[0]], p.year) || s.vps.join() !== p.vps.join()) this.updateSeals(s);
    if (s.globe !== p.globe) this.setProjection(s.globe);
    if (s.journey !== p.journey) {
      this.followPaused = false;
      if (!s.journey) this.map.easeTo({padding: {top: 0, bottom: 0, left: 0, right: 0}, duration: 600});
    }
    if (s.progress !== p.progress || (s.playing && !p.playing)) this.followPaused = false;
    if (s.journey && s.journey === p.journey && s.follow !== p.follow) {
      this.followPaused = false;
      const g = this.geo(s.journey)!;
      if (s.follow) this.followCamera(s, g, true);
      else this.fitJourney(g);
    }
    // The auto camera frames afresh (closing in if need be) when turned on, on play, on a new viewpoint and
    // when the reader moves the year; while playing it only widens.
    const jumped = !s.playing && !s.scrubbing && s.year !== p.year;
    if (s.autoCamera && (!p.autoCamera || (s.playing && !p.playing) || s.vps.join() !== p.vps.join() || jumped || (p.scrubbing && !s.scrubbing))) {
      this.widen.reset();
    }
    if (s.playing && !p.playing) {
      this.dwell = 0;
      this.paceRate = NaN;
      if (s.journey) {
        const g = this.geo(s.journey)!;
        if (s.progress >= stepCount(g) - 1) this.store.set({progress: 0});
      } else if (s.year >= scaleFor(s).max - 0.5) {
        this.store.set({year: scaleFor(s).min});
      }
    }
    if (!s.playing) this.travelTarget = this.travelTarget !== null && p.playing ? null : this.travelTarget;
    this.needsLayers = true;
    this.scheduleUrl();
  }

  private scheduleUrl() {
    clearTimeout(this.urlTimer);
    this.urlTimer = window.setTimeout(() => {
      const s = this.store.state;
      const g = this.geo(s.journey);
      writeUrl(s, g ? Math.min(g.stops.length, Math.round(s.progress)) : null);
    }, 250);
  }

  // ── Frame loop: playback, fog easing, layers ─────────────────────────────

  private frame(now: number) {
    const dt = Math.min(0.1, (now - this.last) / 1000);
    this.last = now;
    const s = this.store.state;
    const geo = this.geo(s.journey);

    this.capture?.tick(dt);
    if (this.store.state.playing || this.travelTarget !== null) this.advance(dt, this.store.state, geo);

    const st = this.store.state;
    const highlight = st.region ? this.data.regionIndex.get(st.region) ?? null : null;
    if (highlight !== this.highlightFor) {
      this.highlightFor = highlight;
      this.highlightMask = highlight === null ? null : this.regionMask(st.region!);
    }
    const riverYear = Math.floor(st.year);
    if (riverYear !== this.riverYear && this.map.getLayer('rivers')) {
      for (const id of ['rivers', 'lakes', 'lake-shore']) this.map.setFilter(id, riverFilter(riverYear));
      this.riverYear = riverYear;
    }
    const sight = geo ? this.sight(geo) : null;
    const fogKey = `${st.vps.join()}|${Math.round(st.year * 2)}|${highlight}|${st.journey}|${geo ? Math.round(st.progress * 40) : 0}`;
    let seen: Float32Array | null = null;
    if (fogKey !== this.fogKey) {
      this.fogKey = fogKey;
      seen = sight ? sight.at(st.progress) : null;
      this.field.setView(st.vps, st.year, this.highlightMask, new Set(this.data.viewpoints.filter(v => v.oral).map(v => v.id)), seen);
    }
    const fogChanged = this.field.step(dt, this.tau);
    const visChanged = this.model.updateVisibility(st, now, sight ? sight.seen : null);
    const journeyCities = new Set<string>();
    if (geo) for (const x of geo.stops) if (x.stop.city) journeyCities.add(x.stop.city);
    const home = homeAt(this.data.vp[st.vps[0]], st.year);
    const homeCity = this.data.cities.find(c => Math.abs(c.lat - home.lat) < 0.3 && Math.abs(c.lon - home.lon) < 0.3)?.id ?? null;
    // The globe paints its labels when the map redraws; a new year or viewpoint changes them without moving
    // the camera, so ask for that redraw or the old names stay up until the next drag.
    if (this.model.declutter(st, journeyCities, homeCity, now) && st.globe) this.map.triggerRepaint();
    const pulsing = this.model.cityViews.some(v => now - v.appearedAt < 1400) || this.model.arrivalPulsing(now);
    this.ui.timeline.setPace(!geo && st.playing && this.journeyUnderWay(st.year), st);
    if (fogChanged || visChanged || this.needsLayers || pulsing || geo) {
      this.needsLayers = false;
      const others = this.travellers(st, geo);
      if (geo) this.ui.journeyCard.setMeanwhile(others);
      this.overlay.setProps({layers: this.model.layers({state: st, fogUniforms: this.uniforms(st), geo, vpColor: this.data.vp[geo?.journey.viewpoint ?? st.vps[0]].color, now, others, routes: this.routeViews(st, geo)})});
    }
    if (geo || st.year >= 1957) this.ui.inset.update(st, geo, now);
    if (geo && st.follow) this.followCamera(st, geo, false);
    const card = !!(st.city || st.region || st.invention || st.book || st.living);
    if (st.autoCamera && !geo && !st.scrubbing && !card) {
      this.widen.update(st.vps, st.year, homeAt(this.data.vp[st.vps[0]], st.year), this.widenPadding(), st.globe, now);
    }
    requestAnimationFrame(t => this.frame(t));
  }

  private advance(dt: number, s: State, geo: JourneyGeo | null) {
    if (!geo) {
      const sc = scaleFor(s);
      let x = sc.toX(s.year) + (dt * s.speed) / PLAY_SECONDS;
      let year = sc.fromX(x);
      if (s.allJourneys && dt > 0) {
        // Each journey under way gets its own time on screen, so playback slows as much as the shortest of
        // them needs, eases into and out of that pace, and slows ahead of a start rather than braking at it.
        const normal = (year - s.year) / dt;
        const target = Math.min(normal, this.journeyRate(s.year, s.journeySpeed));
        const k = 1 - Math.exp(-dt / (target < this.paceRate ? EASE_SECONDS / 3 : EASE_SECONDS));
        this.paceRate = Number.isFinite(this.paceRate) ? Math.exp(Math.log(this.paceRate) + (Math.log(Math.max(target, 1e-6)) - Math.log(this.paceRate)) * k) : target;
        year = Math.min(year, s.year + dt * this.paceRate);
        // Never skip a journey's start.
        for (const j of this.shown(s)) {
          const t0 = j.t[0];
          // (A start already reached, give or take rounding, holds nothing up: re-snapping to it would freeze playback.)
          if (t0 > s.year + 1e-6 && t0 <= year) year = t0;
        }
        x = sc.toX(year);
        for (const j of this.shown(s)) {
          const t0 = j.t[0];
          if (t0 > s.year - 1e-9 && t0 <= year && t0 !== this.announced) {
            this.announced = t0;
            this.ui.timeline.showCaption(t('{name} sets out', {name: tx.journey(j.id, 'name', j.name)}), this.data.vp[j.viewpoint].color);
          }
        }
      }
      this.announceMoments(s, s.year, year);
      if (x >= 1) this.store.set({year: sc.max, playing: false});
      else this.store.set({year});
      return;
    }
    const max = stepCount(geo) - 1;
    const target = this.travelTarget ?? max;
    // Also run at the first and final stop, before the end-of-journey check.
    if (this.ui.journeyCard.advance(dt, s)) return;
    if (s.progress >= target - 1e-6) {
      this.travelTarget = null;
      if (s.playing && s.progress >= max - 1e-6) this.store.set({playing: false, progress: max});
      return;
    }
    if (this.dwell > 0) {
      this.dwell -= dt * s.speed;
      return;
    }
    const k = Math.floor(s.progress + 1e-6);
    const dur = k >= geo.stops.length - 1 ? 2.4 : legDuration(geo.legs[k]);
    let next = s.progress + (dt * s.speed) / dur;
    if (Math.floor(next + 1e-6) > k) {
      next = Math.min(k + 1, target);
      this.dwell = s.playing ? 1.0 : 0;
    }
    this.store.set({progress: Math.min(next, target)});
  }

  private announced = NaN;
  private routeCache: {key: string; views: RouteView[]} = {key: '', views: []};
  private relativeCache: {key: string; views: RouteView[]} = {key: '', views: []};

  /** The journey list's matches, drawn whole while the list is open and nothing is being followed. */
  private routeViews(s: State, geo: JourneyGeo | null): RouteView[] {
    if (geo) return this.relativeViews(s, geo);
    if (!s.routes || s.panel !== 'journeys') return [];
    const key = `${s.routes.join(',')}|${getLang()}`;
    if (key !== this.routeCache.key) this.routeCache = {key, views: s.routes.flatMap(id => this.routeView(id))};
    return this.routeCache.views;
  }

  /**
   * While following a journey, its relatives stay faintly on the map: each party it sent out, once that party
   * has set out (Gan Ying from Ban Chao's Kucha), and, while following a party, the journey it belongs to.
   */
  private relativeViews(s: State, geo: JourneyGeo): RouteView[] {
    const j = geo.journey;
    const kids = (this.data.journeyChildren.get(j.id) ?? []).filter(c => s.year >= c.t[0]).map(c => c.id);
    const ids = j.parent ? [j.parent, ...kids] : kids;
    const key = `${j.id}>${ids.join(',')}|${getLang()}`;
    if (key !== this.relativeCache.key) this.relativeCache = {key, views: ids.flatMap(id => this.routeView(id, true))};
    return this.relativeCache.views;
  }

  private routeView(id: string, faint = false): RouteView[] {
    const g = this.geo(id);
    if (!g) return [];
    const j = g.journey;
    const paths = g.legs.filter(l => l.onMap).map(l => l.points);
    return paths.length ? [{id, name: tx.journey(id, 'name', j.name), years: tx.journey(id, 'years', j.years), color: hexToRgb(this.data.vp[j.viewpoint].color), paths, faint}] : [];
  }

  /** The journeys timeline playback shows: every one, or (?journeys=own) only the viewpoint's own. */
  private shown(s: State = this.store.state) {
    return s.ownJourneys ? this.data.journeys.filter(j => s.vps.includes(j.viewpoint)) : this.data.journeys;
  }

  private journeyUnderWay(year: number) {
    return this.shown().some(j => year >= j.t[0] && year <= j.t[j.t.length - 1] + FADE_YEARS);
  }

  /** Playback's eased rate in years a second while every journey is shown; NaN until playing starts. */
  private paceRate = NaN;

  /**
   * The rate (years a second) the journeys around `year` ask for. Each under way wants `journeySeconds` of its
   * length on screen; together they share the screen, so the pace is the geometric mean of theirs (a short
   * voyage during a long migration plays a little quicker than alone, and the migration a little slower). A
   * journey about to set out asks for a pace that reaches its own after about EASE_SECONDS.
   */
  private journeyRate(year: number, factor: number) {
    const own = (t0: number, t1: number) => (Math.max(t1 - t0, 0.05) / journeySeconds(t1 - t0)) * factor;
    let logs = 0;
    let n = 0;
    let ahead = Infinity;
    for (const j of this.shown()) {
      const t0 = j.t[0];
      const t1 = j.t[j.t.length - 1];
      if (year >= t0 && year <= t1 + FADE_YEARS) {
        logs += Math.log(own(t0, t1));
        n++;
      } else if (t0 > year) ahead = Math.min(ahead, own(t0, t1) + (t0 - year) / EASE_SECONDS);
    }
    return Math.min(n ? Math.exp(logs / n) : Infinity, ahead);
  }

  /**
   * Everyone else on the map. During timeline playback (with "every journey" on): each journey under way,
   * fading after it ends. While following a journey: its contemporaries, named when they are near.
   */
  private travellers(s: State, geo: JourneyGeo | null): (Traveller & {km: number; where: string})[] {
    if (!geo && !s.allJourneys) return [];
    const me = geo ? travelled(geo, s.progress).pos : null;
    const ref = me ? me[0] : this.map.getCenter().lng;
    const out: (Traveller & {km: number; where: string})[] = [];
    for (const j of geo ? this.data.journeys : this.shown(s)) {
      if (geo && j.id === geo.journey.id) continue;
      const g = this.geo(j.id)!;
      const [t0, t1] = span(g);
      if (s.year < t0 || s.year > t1 + (geo ? 0 : FADE_YEARS)) continue;
      const at = atYear(g, Math.min(s.year, t1));
      if (!at.pos) continue;
      // Draw on the world copy nearest the followed traveller (or the view).
      const shift = Math.round((ref - at.pos[0]) / 360) * 360;
      const pos: [number, number] = [at.pos[0] + shift, at.pos[1]];
      const d = me ? km(me, pos) : 0;
      out.push({
        id: j.id,
        name: tx.journey(j.id, 'name', j.name),
        pos,
        trail: shift ? at.trail.map(t => t.map(([x, y]) => [x + shift, y] as [number, number])) : at.trail,
        color: hexToRgb(this.data.vp[j.viewpoint].color),
        alpha: s.year > t1 ? Math.max(0, 1 - (s.year - t1) / FADE_YEARS) : 1,
        labelled: !geo || d < NEAR_KM,
        ghost: !!geo,
        km: d,
        where: placeAt(g, at.progress),
      });
    }
    return out.sort((a, b) => a.km - b.km);
  }

  private announceMoments(s: State, from: number, to: number) {
    for (const m of momentsFor(this.data, s)) {
      if (m.year > from && m.year <= to) this.ui.timeline.showCaption(tx.moment(m.label), this.data.vp[m.vp].color);
    }
    // The plant or animal being followed: each viewpoint it reaches, as the years pass.
    const lv = s.living ? this.data.livingById.get(s.living) : undefined;
    for (const [i, a] of (lv?.spread ?? []).entries()) {
      if (lv && a.vp && a.mid > from && a.mid <= to)
        this.ui.timeline.showCaption(t('{thing} reaches {place}', {thing: tx.living(lv.id, 'name', lv.name), place: tx.arrival(lv.id, i, 'place', a.place)}), this.data.vp[a.vp].color);
    }
    for (const x of this.data.inventions) {
      const said = x.book ? 'Published: ' : 'Invented: ';
      if (x.mid > from && x.mid <= to && inventionKnown({grid: this.grid, field: this.field}, x, s.vps, x.mid)) this.ui.timeline.showCaption(isZh() ? `${t(said)}${tx.invention(x.id, 'name', x.name)}` : `${said}${x.name.charAt(0).toLowerCase()}${x.name.slice(1)}`, '#8a6628');
    }
  }

  private uniforms(s: State): FogLayerUniforms {
    const a = this.data.vp[s.vps[0]].color;
    const b = this.data.vp[s.vps[1] ?? s.vps[0]].color;
    return {
      mode: s.compare && s.vps.length === 2 ? 1 : 0,
      noiseScale: 9,
      paper: rgb01(PAPER_FOG),
      edge: rgb01(EDGE),
      colorA: rgb01(a),
      colorB: rgb01(b),
      colorBoth: rgb01(mixHex(a, b, 0.5, 0.08)),
      highlight: rgb01(HIGHLIGHT),
    };
  }

  // ── Journeys ─────────────────────────────────────────────────────────────

  /** Follow a journey from its start, from the moment `year` (switching from another traveller), or from `stop`. */
  startJourney(id: string, year?: number, stop?: number) {
    const g = this.geo(id);
    if (!g) return;
    this.travelTarget = null;
    // Opened from the list, or hopping from one journey to another that was: the way back stays the list.
    if (!this.store.state.journey) this.backToList = isListPanel(this.store.state.panel) ? this.store.state.panel : null;
    this.store.set({
      journey: id,
      progress: stop ?? (year === undefined ? 0 : progressForYear(g, year, false)),
      playing: false,
      vps: [g.journey.viewpoint],
      compare: false,
      panel: 'none',
      details: false,
      city: null,
      region: null,
      regionCell: null,
      invention: null,
      book: null,
      living: null,
      globe: g.journey.globe ? true : this.store.state.globe,
    });
    if (this.store.state.follow) this.followCamera(this.store.state, g, true);
    else this.fitJourney(g);
  }

  /** Open a journey from a card at the stop where it comes to that place, or from its start if it never does. */
  private openJourneyAt(id: string, at?: JourneyAt) {
    const g = this.geo(id);
    if (g) this.startJourney(id, undefined, at ? this.stopAt(g, at) : undefined);
  }

  /**
   * Where a journey comes to a place: its stop at a city (or the first within 30 km of it), its first stop
   * inside a region, or its first stop near a point. Failing those, the stop that comes closest; a journey that
   * only made a region known, without going there, comes closest to the region's middle.
   */
  private stopAt(g: JourneyGeo, at: JourneyAt): number | undefined {
    const on = g.stops.map((st, i) => ({i, lat: st.stop.lat, lon: st.stop.lon})).filter((x): x is {i: number; lat: number; lon: number} => x.lat !== undefined && x.lon !== undefined);
    const dist = (lat: number, lon: number) => on.map(x => ({i: x.i, d: km([x.lon, x.lat], [lon, lat])}));
    const near = (lat: number, lon: number) => {
      const ds = dist(lat, lon);
      return (ds.find(x => x.d < 30) ?? ds.sort((a, b) => a.d - b.d)[0])?.i;
    };
    if (at.city) {
      const c = this.data.cityById.get(at.city);
      const i = g.stops.findIndex(st => st.stop.city === at.city);
      return i >= 0 ? i : c ? near(c.lat, c.lon) : undefined;
    }
    if (at.region) {
      const r = this.data.regionById.get(at.region);
      if (!r) return undefined;
      const inside = on.find(x => {
        const cell = cellAt(this.grid, x.lat, x.lon);
        const own = cell >= 0 ? this.data.regions[this.grid.region[cell]] : undefined;
        return !!own && (own.id === r.id || own.parents.includes(r.id) || own.within.includes(r.id));
      });
      if (inside) return inside.i;
      return r.label ? dist(r.label[1], r.label[0]).sort((a, b) => a.d - b.d)[0]?.i : undefined;
    }
    if (at.point) return near(at.point[1], at.point[0]);
    return undefined;
  }

  private sight(g: JourneyGeo): Sight {
    let s = this.sightCache.get(g.journey.id);
    if (!s) {
      s = new Sight(this.grid, g);
      this.sightCache.set(g.journey.id, s);
    }
    return s;
  }

  /** Room the panels take, so "centred" means centred in the open part of the map: the cards on the right, and
   * the left panel when a list is open. */
  private cameraPadding() {
    if (this.capture) return this.capture.padding();
    const s = this.store.state;
    const narrow = innerWidth < 760;
    return narrow
      ? {top: 120, bottom: Math.round(innerHeight * 0.56), left: 0, right: 0}
      : {top: 90, bottom: 110, left: isListPanel(s.panel) ? 400 : 20, right: (document.querySelector<HTMLElement>('.card-stack')?.offsetWidth ?? 392) + 28};
  }

  /** The widening frame runs with no card or journey open: only the top bar and the timeline cover the map. */
  private widenPadding() {
    if (this.capture) return this.capture.framePadding();
    const s = this.store.state;
    const narrow = innerWidth < 760;
    return narrow ? {top: 110, bottom: 150, left: 16, right: 16} : {top: 90, bottom: 130, left: isListPanel(s.panel) ? 400 : 40, right: 40};
  }

  /**
   * Reading holds the journey: a card opened while it plays (a city, a region) pauses it, so the traveller
   * and the camera stay put, and closing that card carries on. Pressing play with the card open just plays.
   */
  private holdForReading(s: State, p: State) {
    const card = (x: State) => !!(x.city || x.region || x.invention || x.book || x.living);
    if (!s.journey || s.journey !== p.journey || (s.playing && card(s))) this.heldForCard = false;
    if (!s.journey || s.journey !== p.journey) return;
    if (card(s) && !card(p) && s.playing) {
      this.heldForCard = true;
      queueMicrotask(() => this.store.set({playing: false}));
    } else if (!card(s) && card(p) && this.heldForCard) {
      this.heldForCard = false;
      if (!s.playing) queueMicrotask(() => this.store.set({playing: true}));
    }
  }

  /** A comfortable zoom for following: closer for short legs (Everest), wider for ocean crossings. */
  private followZoom(g: JourneyGeo) {
    if (this.capture?.opts.zoom) return this.capture.opts.zoom;
    const kms = g.legs.filter(l => l.onMap && l.km > 0).map(l => l.km).sort((a, b) => a - b);
    if (!kms.length) return 3;
    const median = kms[Math.floor(kms.length / 2)];
    const z = 6.4 - Math.log2(Math.max(1, median) / 160);
    return Math.max(this.store.state.globe ? 1.8 : 2.4, Math.min(6.8, z));
  }

  /** Keep the traveller centred: glide along legs frame by frame, fly across jumps. */
  private followCamera(s: State, g: JourneyGeo, entering: boolean) {
    // Our own flight runs to its end, however late its frames come (a slow device, a page still loading): a
    // follow step mid-flight would stop it short of its zoom.
    if (this.followPaused || ((performance.now() < this.flightUntil || this.map.isMoving()) && !entering)) return;
    const {pos} = travelled(g, s.progress);
    if (!pos) return;
    const center: [number, number] = [pos[0], clampLat(pos[1], s.globe)];
    const padding = this.cameraPadding();
    if (entering) {
      this.flightUntil = performance.now() + 1700;
      this.map.flyTo({center, zoom: this.followZoom(g), padding, duration: 1600, essential: true});
      return;
    }
    const c = this.map.getCenter();
    const dLng = ((center[0] - c.lng + 540) % 360) - 180;
    if (Math.abs(dLng) < 1e-5 && Math.abs(center[1] - c.lat) < 1e-5) return;
    const a = this.map.project(c);
    const b = this.map.project([c.lng + dLng, center[1]]);
    if (Math.hypot(a.x - b.x, a.y - b.y) > 260) {
      this.flightUntil = performance.now() + 950;
      this.map.easeTo({center: [c.lng + dLng, center[1]], padding, duration: 900});
    } else {
      this.map.jumpTo({center: [c.lng + dLng, center[1]], padding});
    }
  }

  closeJourney() {
    this.travelTarget = null;
    this.store.set({journey: null, playing: false, progress: 0, details: false, ...(this.backToList ? {panel: this.backToList} : {})});
    this.backToList = null;
  }

  private fitJourney(g: JourneyGeo) {
    this.map.setPadding({top: 0, bottom: 0, left: 0, right: 0});
    if (g.journey.focus) {
      const [lng, lat] = g.journey.focus;
      this.map.flyTo({center: [lng, lat], zoom: innerWidth < 760 ? 1.4 : 2.1, duration: 1800, essential: true});
      return;
    }
    if (!g.bounds) return;
    const narrow = innerWidth < 760;
    const pad = this.capture
      ? this.capture.padding()
      : narrow
      ? {top: 90, bottom: Math.round(innerHeight * 0.45), left: 30, right: 30}
      : {top: 110, bottom: 170, left: isListPanel(this.store.state.panel) ? 420 : 60, right: (document.querySelector<HTMLElement>('.card-stack')?.offsetWidth ?? 392) + 50};
    const [[w, sb], [e, n]] = g.bounds;
    const lat = (v: number) => clampLat(v, this.store.state.globe);
    if (e - w < 0.5 && n - sb < 0.5) {
      this.map.flyTo({center: [(w + e) / 2, lat((n + sb) / 2)], zoom: 6, duration: 1600});
      return;
    }
    const cam = this.map.cameraForBounds(
      [
        [w, lat(sb)],
        [e, lat(n)],
      ],
      {padding: pad, maxZoom: 5.5},
    );
    if (cam) this.map.flyTo({...cam, duration: 1700, essential: true});
  }

  step(dir: -1 | 1) {
    const s = this.store.state;
    const g = this.geo(s.journey);
    if (g) {
      const max = stepCount(g) - 1;
      const k = dir > 0 ? Math.floor(s.progress + 1e-6) + 1 : Math.ceil(s.progress - 1e-6) - 1;
      const target = Math.max(0, Math.min(max, k));
      this.store.set({playing: false});
      if (dir > 0 && target === Math.floor(s.progress + 1e-6) + 1) {
        this.travelTarget = target;
        this.dwell = 0;
      } else {
        this.travelTarget = null;
        this.store.set({progress: target});
      }
      return;
    }
    const ms = momentsFor(this.data, s);
    const m = dir > 0 ? ms.find(x => x.year > s.year + 0.5) : [...ms].reverse().find(x => x.year < s.year - 0.5);
    if (m) {
      this.store.set({year: m.year, playing: false});
      this.ui.timeline.showCaption(tx.moment(m.label), this.data.vp[m.vp].color);
    }
  }

  // ── Places ───────────────────────────────────────────────────────────────

  private labelCell(regionId: string): number | null {
    const r = this.data.regionById.get(regionId);
    if (!r?.label) return null;
    const i = this.data.regionIndex.get(regionId)!;
    const c = cellAt(this.grid, r.label[1], r.label[0]);
    if (c >= 0 && this.grid.region[c] === i) return c;
    for (let k = 0; k < this.grid.count; k++) if (this.grid.region[k] === i) return k;
    return c >= 0 ? c : null;
  }

  openRegion(id: string, fly: boolean) {
    const r = this.data.regionById.get(id);
    if (!r) return;
    this.store.set({region: id, regionCell: this.labelCell(id), city: null});
    if (fly && r.label) this.map.flyTo({center: [r.label[0], clampLat(r.label[1], this.store.state.globe)], zoom: Math.max(this.map.getZoom(), r.cells > 600 ? 2.2 : r.cells > 120 ? 3 : 4), duration: 1400});
  }

  openCity(id: string, fly: boolean) {
    const c = this.data.cityById.get(id);
    if (!c) return;
    this.store.set({city: id, region: null, regionCell: null, invention: null, book: null, living: null});
    if (fly) this.map.flyTo({center: [c.lon, c.lat], zoom: Math.max(this.map.getZoom(), 4.2), duration: 1400});
  }

  /** Open an invention at its year and centre its birthplace, even when already visible. */
  openInvention(id: string) {
    const x = this.data.inventionById.get(id);
    if (!x) return;
    const s = this.store.state;
    if (s.journey) this.closeJourney();
    const narrow = innerWidth < 760;
    this.store.set({invention: id, year: x.mid, playing: false, ...(narrow ? {panel: 'none' as const} : {})});
    this.map.flyTo({
      center: [x.lon, clampLat(x.lat, this.store.state.globe)],
      zoom: Math.max(this.map.getZoom(), 3),
      padding: narrow ? this.cameraPadding() : {top: 0, bottom: 0, left: 0, right: 0},
      duration: 1200,
      essential: true,
    });
  }

  /** Open a book from the shelf: a bound book that is also an invention as that invention; a work of its time
   * at the year it was written; a modern study at the year already shown. */
  async openBook(id: string) {
    const books = await loadBooks(this.data);
    const b = books?.byId.get(id);
    if (!b) return;
    if (b.invention) return this.openInvention(b.invention);
    if (this.store.state.journey) this.closeJourney();
    const narrow = innerWidth < 760;
    this.store.set({book: id, playing: false, ...(b.kind === 'work' && b.year !== undefined ? {year: clampYear(b.year)} : {}), ...(narrow ? {panel: 'none' as const} : {})});
  }

  /** The book before or after the open one on the shelf (a bound book open as its invention counts as itself). */
  private async stepBook(dir: -1 | 1) {
    const books = await loadBooks(this.data);
    if (!books) return;
    const s = this.store.state;
    const id = s.book ?? (s.invention ? this.data.inventionById.get(s.invention)?.book : undefined);
    const shelf = bookShelf(books);
    const i = shelf.findIndex(b => b.id === id);
    const next = i < 0 ? undefined : shelf[i + dir];
    if (next) void this.openBook(next.id);
  }

  /** What a book made known: a region as one viewpoint knew it, in the year the book took it furthest. */
  showRegionAs(vp: VpId | '*', region: string, year: number) {
    if (this.store.state.journey) this.closeJourney();
    this.store.set({...(vp === '*' ? {} : {vps: [vp], compare: false}), year: clampYear(year), playing: false});
    this.openRegion(region, true);
  }

  /** When a viewpoint came to know a plant or animal, on the timeline's scale. */
  private livingYear(x: Living, vp: VpId): number {
    return Math.max(START, Math.min(PRESENT, Math.round(x.kind === 'music' ? x.origin.mid : x.known[vp] ?? x.origin.mid)));
  }

  /** Open a plant or animal at the year the viewpoint came to know it (or at `year`), framing where it spread. */
  openLiving(id: string, year?: number) {
    const x = this.data.livingById.get(id);
    if (!x) return;
    if (this.store.state.journey) this.closeJourney();
    const narrow = innerWidth < 760;
    this.store.set({living: id, year: year ?? this.livingYear(x, this.store.state.vps[0]), playing: false, ...(narrow ? {panel: 'none' as const} : {})});
    this.frameLiving(x, true);
  }

  /** Go to a place on the followed plant or animal's way: its year, the map over it, its name and a pulse. */
  pickArrival(i: number) {
    const x = this.store.state.living ? this.data.livingById.get(this.store.state.living) : undefined;
    const a = x?.spread[i];
    if (!a) return;
    this.store.set({arrival: i, year: Math.max(START, Math.round(a.mid)), playing: false});
    this.model.pulseArrival(performance.now());
    this.needsLayers = true;
    this.map.flyTo({center: [a.lon, clampLat(a.lat, this.store.state.globe)], zoom: Math.max(this.map.getZoom(), 3.5), duration: 1200, essential: true});
  }

  /** Bring a plant or animal's origin to the middle of the open map: between the list and the card on a wide
   * screen, above the card on a narrow one, close enough to see the land around it. */
  private frameLiving(x: Living, animate: boolean) {
    const s = this.store.state;
    const narrow = innerWidth < 760;
    const zoom = s.globe ? Math.max(this.map.getZoom(), 1.8) : Math.max(2.2, Math.min(this.map.getZoom(), 3));
    // The left list and the right card are both 400px wide: offset by half of whatever one is open alone.
    const left = !narrow && (s.panel === 'journeys' || s.panel === 'discoveries') ? 400 : 0;
    const right = narrow ? 0 : 400;
    const at = {
      center: [x.origin.lon, clampLat(x.origin.lat, s.globe)] as [number, number],
      zoom,
      offset: [(left - right) / 2, 0] as [number, number],
      padding: narrow ? this.cameraPadding() : {top: 0, bottom: 0, left: 0, right: 0},
    };
    // An instant fly rather than a jump, since only a fly takes an offset.
    this.map.flyTo({...at, duration: animate ? 1200 : 0, essential: true});
  }

  private choose(e: SearchEntry) {
    if (e.t === 'living') this.openLiving(e.id);
    else if (e.t === 'invention') this.openInvention(e.id);
    else if (e.t === 'journey') this.startJourney(e.id);
    else if (e.t === 'city') this.openCity(e.id, true);
    else this.openRegion(e.id, true);
  }

  private applyStartLinks() {
    const s = this.store.state;
    const g = this.geo(s.journey);
    if (g) {
      if (s.follow) this.followCamera(s, g, true);
      else this.fitJourney(g);
    }
    if (s.living) this.frameLiving(this.data.livingById.get(s.living)!, false);
    else if (s.invention) {
      const x = this.data.inventionById.get(s.invention)!;
      this.map.jumpTo({
        center: [x.lon, clampLat(x.lat, s.globe)],
        zoom: Math.max(this.map.getZoom(), 3),
        padding: innerWidth < 760 ? this.cameraPadding() : {top: 0, bottom: 0, left: 0, right: 0},
      });
    } else if (s.city) {
      const c = this.data.cityById.get(s.city)!;
      this.map.jumpTo({center: [c.lon, c.lat], zoom: 4});
    } else if (s.region) {
      const r = this.data.regionById.get(s.region)!;
      if (r.label) this.map.jumpTo({center: [r.label[0], clampLat(r.label[1], s.globe)], zoom: r.cells > 600 ? 2.2 : 3.2});
    }
  }

  private ensureHomeVisible(s: State) {
    const home = homeAt(this.data.vp[s.vps[0]], s.year);
    const b = this.map.getBounds();
    const inView = b.contains([home.lon, home.lat]) || b.contains([home.lon + 360, home.lat]) || b.contains([home.lon - 360, home.lat]);
    if (!inView) this.map.flyTo({center: [home.lon, Math.max(-50, Math.min(55, home.lat - 6))], duration: 1500, essential: true});
  }

  private setProjection(globe: boolean) {
    // The style only has to be parsed, not fully loaded; before that MapLibre throws, so retry once it is.
    try {
      this.map.setProjection({type: globe ? 'globe' : 'mercator'});
    } catch {
      this.map.once('style.load', () => this.setProjection(this.store.state.globe));
      return;
    }
    if (globe && this.map.getZoom() < 1.4) this.map.easeTo({zoom: 1.6, duration: 600});
    this.needsLayers = true;
  }

  private updateSeals(s: State) {
    for (const m of this.seals) m.remove();
    this.seals = s.vps.map(id => {
      const vp = this.data.vp[id];
      const home = homeAt(vp, s.year);
      const el = h(
        'div.seal',
        {title: `${vp.special ? t('Where people began') : t('Home of {vp}', {vp: tx.viewpoint(vp.id, 'longName', vp.longName)})}: ${tx.name(home.place)}`},
        h('div.seal-inner', {html: sealSvg(vp.seal, vp.color, 26)}),
      );
      return new Marker({element: el, anchor: 'bottom-right', offset: [-2, -2]}).setLngLat([home.lon, home.lat]).addTo(this.map);
    });
  }

  // ── Input ────────────────────────────────────────────────────────────────

  private bindMap() {
    const map = this.map;
    map.on('click', (e: MapLayerMouseEvent) => {
      const pick = this.overlay.pickObject({x: e.point.x, y: e.point.y, radius: 6, layerIds: PICKABLE});
      if (pick?.layer?.id === 'others') {
        this.startJourney((pick.object as Traveller).id, this.store.state.year);
        return;
      }
      if (pick?.layer?.id === 'routes') {
        // From a party back to the journey it belongs to: pick that journey up at the same moment.
        const r = (pick.object as {r: RouteView}).r;
        const cur = this.store.state.journey;
        const isParent = !!cur && this.data.journeyById.get(cur)?.parent === r.id;
        this.startJourney(r.id, isParent ? this.store.state.year : undefined);
        return;
      }
      if (pick?.layer?.id === 'living-points') {
        // A place on the way: go there, in the year it arrived; the origin just centres the map on it.
        const p = pick.object as LivingPoint;
        if (p.index >= 0) this.pickArrival(p.index);
        else this.map.flyTo({center: p.pos, zoom: Math.max(this.map.getZoom(), 3), duration: 1200, essential: true});
        return;
      }
      if (pick?.layer?.id.startsWith('inventions')) {
        this.openInvention((pick.object as InventionView).inv.id);
        return;
      }
      if (pick?.layer?.id.startsWith('cities')) {
        this.openCity((pick.object as CityView).city.id, false);
        return;
      }
      if (pick?.layer?.id === 'journey-stops') {
        this.travelTarget = null;
        this.store.set({progress: (pick.object as {i: number}).i, playing: false});
        return;
      }
      const cell = cellAt(this.grid, e.lngLat.lat, e.lngLat.lng);
      const ri = cell >= 0 ? this.grid.region[cell] : 0xffff;
      if (ri === 0xffff) {
        this.store.set({region: null, regionCell: null, city: null, invention: null, book: null, living: null});
        return;
      }
      this.store.set({region: this.data.regions[ri].id, regionCell: cell, city: null});
    });
    map.on('mousemove', (e: MapLayerMouseEvent) => {
      if (!this.pendingHover) requestAnimationFrame(() => this.hover());
      this.pendingHover = e;
    });
    map.getCanvas().addEventListener('mouseleave', () => {
      this.pendingHover = null;
      this.tip.classList.remove('show');
    });
    map.on('movestart', () => this.tip.classList.remove('show'));
    // Touching the map hands the camera back to the reader; the timeline's camera button turns it on again.
    // Listened for on the map itself, since a move already under way (our own easing) starts no new one.
    const handBack = () => {
      if (this.store.state.autoCamera) this.store.set({autoCamera: false});
    };
    for (const type of ['pointerdown', 'wheel'] as const) map.getCanvasContainer().addEventListener(type, handBack, {passive: true});
    map.on('movestart', e => {
      if (e.originalEvent) handBack();
    });
    map.on('dragstart', () => {
      if (this.store.state.journey && this.store.state.follow) this.followPaused = true;
    });
    map.on('moveend', () => (this.needsLayers = true));
    map.on('move', () => (this.needsLayers = true));
    // Globe labels are painted with the map's own frame so they never lag behind the dots.
    let labelsShown = false;
    map.on('render', () => {
      const st = this.store.state;
      if (!st.globe && !labelsShown) return;
      this.model.drawLabels(this.labelCanvas, st);
      labelsShown = st.globe;
    });
  }

  private pendingHover: MapLayerMouseEvent | null = null;

  private hover() {
    const e = this.pendingHover;
    this.pendingHover = null;
    if (!e || window.matchMedia('(pointer: coarse)').matches) return;
    const s = this.store.state;
    const pick = this.overlay.pickObject({x: e.point.x, y: e.point.y, radius: 6, layerIds: PICKABLE});
    const canvas = this.map.getCanvas();
    let text: HTMLElement | null = null;
    if (pick?.layer?.id === 'others') {
      const o = pick.object as Traveller & {where: string};
      text = h('div', h('strong', o.name), h('span.tip-sub', ` · ${o.where}`), h('div.tip-level', t(s.journey ? 'Click to follow instead' : 'Click to follow')));
      canvas.style.cursor = 'pointer';
    } else if (pick?.layer?.id === 'routes') {
      const r = (pick.object as {r: RouteView}).r;
      text = h('div', h('strong', r.name), h('span.tip-sub', ` · ${r.years}`), h('div.tip-level', t('Click to follow')));
      canvas.style.cursor = 'pointer';
    } else if (pick?.layer?.id === 'living-points') {
      const p = pick.object as LivingPoint;
      text = h('div', h('strong', p.label), h('span.tip-sub', ` · ${formatRange(p.year)}`), p.note ? h('div.tip-level', p.note) : null);
      canvas.style.cursor = 'pointer';
    } else if (pick?.layer?.id.startsWith('inventions')) {
      const x = (pick.object as InventionView).inv;
      text = h('div', h('strong', tx.invention(x.id, 'name', x.name)), h('span.tip-sub', ` · ${formatRange(x.year)}, ${tx.invention(x.id, 'place', x.place)}`));
      canvas.style.cursor = 'pointer';
    } else if (pick?.layer?.id.startsWith('cities')) {
      const v = pick.object as CityView;
      const status = cityStatus(v.city, s.year);
      text = h(
        'div',
        h('strong', v.label),
        status === 'living' ? null : h('span.tip-sub', ` · ${t(status === 'rediscovered' ? 'rediscovered ruin' : status)}`),
        v.wonders?.length ? h('span.tip-sub', ` · ${t('with {wonders}', {wonders: v.wonders.join(isZh() ? '、' : ', ')})}`) : null,
      );
      canvas.style.cursor = 'pointer';
    } else if (pick?.layer?.id === 'journey-stops') {
      const g = this.geo(s.journey)!;
      const st = g.stops[(pick.object as {i: number}).i];
      const k = g.stops.indexOf(st);
      text = h('div', h('strong', tx.stop(g.journey.id, k, 'place', st.stop.place ?? '')), h('span.tip-sub', ` · ${st.stop.date ? tx.stop(g.journey.id, k, 'date', st.stop.date) : formatYear(st.year)}`));
      canvas.style.cursor = 'pointer';
    } else {
      canvas.style.cursor = '';
      const cell = cellAt(this.grid, e.lngLat.lat, e.lngLat.lng);
      const ri = cell >= 0 ? this.grid.region[cell] : 0xffff;
      if (ri !== 0xffff) {
        const r = this.data.regions[ri];
        const vp: VpId = s.vps[0];
        const st = this.field.cellState(vp, cell, s.year);
        const called = r.names.find(n => n.vp === vp && (n.from === undefined || s.year >= n.from) && (n.to === undefined || s.year <= n.to));
        text = h(
          'div',
          h('strong', called ? tx.place(called) : tx.region(r.id, r.name)),
          called ? h('span.tip-sub', ` · ${tx.region(r.id, r.name)}`) : null,
          h('div.tip-level', levelName(vp, st.level)),
        );
      }
    }
    if (!text) {
      this.tip.classList.remove('show');
      return;
    }
    this.tip.replaceChildren(text);
    // Below and right of the pointer, or on its other side where that would run off the screen.
    const {offsetWidth: w, offsetHeight: ht} = this.tip;
    const x = e.point.x + 14 + w > innerWidth - 8 ? e.point.x - 14 - w : e.point.x + 14;
    const y = e.point.y + 14 + ht > innerHeight - 8 ? e.point.y - 14 - ht : e.point.y + 14;
    this.tip.style.transform = `translate(${Math.max(8, x)}px, ${Math.max(8, y)}px)`;
    this.tip.classList.add('show');
  }

  private bindKeys() {
    const editing = (e: KeyboardEvent) => {
      const target = e.target;
      return target instanceof HTMLElement && (target.isContentEditable || !!target.closest('input, textarea, select'));
    };
    const blocked = (e: KeyboardEvent) => e.defaultPrevented || e.isComposing || e.altKey || e.ctrlKey || e.metaKey || editing(e);
    const overlayOpen = () => this.store.state.search || this.store.state.panel === 'about' || this.store.state.panel === 'settings' || !!document.querySelector('.lightbox');

    // Capture card navigation before MapLibre can use arrows to pan a focused map.
    document.addEventListener('keydown', e => {
      if (blocked(e) || e.shiftKey || overlayOpen() || (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight')) return;
      const s = this.store.state;
      const id = s.invention;
      const landmarks = !id && !s.living && !s.book && s.city ? this.ui.journey.landmarkNeighbors(s.city) : null;
      if (!id && !s.book && !landmarks) return;
      e.preventDefault();
      e.stopPropagation();
      if (landmarks) {
        const next = e.key === 'ArrowLeft' ? landmarks.previous : landmarks.next;
        if (next) this.ui.journey.openLandmark(next.id);
        return;
      }
      // A book steps along the shelf, an invention along the inventions (the bound books are on the shelf).
      if (s.book || this.data.inventionById.get(id!)?.book) return void this.stepBook(e.key === 'ArrowLeft' ? -1 : 1);
      const list = this.data.inventions.filter(x => !x.book);
      const i = list.findIndex(x => x.id === id);
      const next = i < 0 ? undefined : list[i + (e.key === 'ArrowLeft' ? -1 : 1)];
      if (next) this.openInvention(next.id);
    }, true);

    document.addEventListener('keydown', e => {
      const t = e.target as HTMLElement;
      if (blocked(e)) return;
      const s = this.store.state;
      if (e.key === '/') {
        e.preventDefault();
        this.store.set({search: true});
      } else if (e.key === 'm' || e.key === 'M') {
        this.ui.top.toggleMusic();
      } else if (e.key === ' ' || e.code === 'Space') {
        if (t?.tagName === 'BUTTON') return;
        e.preventDefault();
        this.store.set({playing: !s.playing});
      } else if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
        if (overlayOpen()) return;
        e.preventDefault();
        const dir = e.key === 'ArrowLeft' ? -1 : 1;
        if (e.shiftKey) this.store.set({year: s.year + dir, playing: false});
        else this.step(dir);
      } else if (e.key === 'Escape') {
        if (s.search) this.store.set({search: false});
        else if (s.panel !== 'none') this.store.set({panel: 'none'});
        else if (s.details) this.store.set({details: false});
        else if (s.city || s.region || s.invention || s.book || s.living) this.store.set({city: null, region: null, regionCell: null, invention: null, book: null, living: null});
        else if (s.journey) this.closeJourney();
      }
    });
  }
}

function initialZoom() {
  const w = innerWidth;
  return w < 600 ? 0.9 : w < 1100 ? 1.35 : w < 1700 ? 1.75 : 2.1;
}

async function main() {
  const loading = document.getElementById('loading')!;
  try {
    const lang = initialLang();
    const [data] = await Promise.all([loadData(), fontsReady()]);
    const zh = lang === 'zh' ? await loadZh(data) : null;
    if (zh) await zhFontsReady(zh.chars);
    setLang(zh ? 'zh' : 'en', zh);
    const grid = buildGrid(data.grid);
    const app = new App(data, grid);
    (window as unknown as {atlas: App}).atlas = app;
    if (app.capture) (window as unknown as {capture: Capture}).capture = app.capture;
    const done = () => {
      loading.classList.add('done');
      setTimeout(() => loading.remove(), 900);
    };
    if (app.map.loaded()) done();
    else {
      app.map.once('load', done);
      setTimeout(done, 4000);
    }
  } catch (err) {
    console.error(err);
    loading.querySelector('.loading-sub')!.textContent = err instanceof Error ? err.message : String(err);
    loading.classList.add('error');
  }
}

main();
