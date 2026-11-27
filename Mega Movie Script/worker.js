// =========================================================
//  MONEY PRINTING ENGINE V3.1 (CLOUDFLARE WORKER EDITION)
//  - Ported from dual_engine_api.php
//  - CORS enabled for https://cinelyx.blogspot.com
//  - Cloudflare Cache API (caches.default) for TMDB responses
// =========================================================

// 1. SECURITY: DOMAIN LOCKING & CORS
const ALLOWED_ORIGINS = [
    'https://cinelyx.blogspot.com'
];

// 2. CONFIGURATION
const TMDB_API_KEY = 'b0ec6ac35b46511436878a68e2ac206c';
const TMDB_BASE_URL = 'https://api.themoviedb.org/3';

export default {
    async fetch(request, env, ctx) {
        const origin = request.headers.get('Origin') || '';

        // Handle CORS Preflight (OPTIONS)
        if (request.method === 'OPTIONS') {
            return new Response(null, {
                status: 204,
                headers: buildCorsHeaders(origin)
            });
        }

        const url = new URL(request.url);
        const action = url.searchParams.get('action') ?? '';
        const id = url.searchParams.get('id') ?? '';
        const page = url.searchParams.get('page') ?? '1';
        const query = url.searchParams.get('query') ?? '';
        const type = url.searchParams.get('type') ?? 'movie';
        const season = url.searchParams.get('s') ?? '1';
        const episode = url.searchParams.get('e') ?? '1';
        const lang = (url.searchParams.get('lang') ?? '').trim();

        let response;
        switch (action) {
            case 'discover':
                response = await serveDiscover(url, page, type, origin, ctx);
                break;
            case 'search':
                response = await serveSearch(query, origin);
                break;
            case 'details':
                response = await serveDetails(url, id, type, origin, ctx);
                break;
            case 'stream_sources':
                response = await serveStreamSources(id, type, season, episode, lang, origin);
                break;
            case 'season_details':
                response = await serveSeasonDetails(url, id, season, origin, ctx);
                break;
            default:
                response = jsonResponse({ status: 'error' }, origin);
        }

        return response;
    }
};

// =================== HELPERS ===================

function buildCorsHeaders(origin) {
    const allowedOrigin = ALLOWED_ORIGINS.includes(origin)
        ? origin
        : ALLOWED_ORIGINS[0];

    return {
        'Access-Control-Allow-Origin': allowedOrigin,
        'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
        'Access-Control-Allow-Headers': 'Content-Type',
        'Vary': 'Origin'
    };
}

function jsonResponse(data, origin, extraHeaders = {}) {
    return new Response(JSON.stringify(data), {
        status: 200,
        headers: {
            ...buildCorsHeaders(origin),
            'Content-Type': 'application/json',
            'X-Robots-Tag': 'noindex, nofollow',
            ...extraHeaders
        }
    });
}

function toBase64(str) {
    const bytes = new TextEncoder().encode(str);
    let binary = '';
    for (let i = 0; i < bytes.length; i++) {
        binary += String.fromCharCode(bytes[i]);
    }
    return btoa(binary);
}

// 3. CACHE SYSTEM (Cloudflare Cache API)
async function getCachedResponse(cacheKeyUrl, origin) {
    const cache = caches.default;
    const cacheRequest = new Request(cacheKeyUrl, { method: 'GET' });
    const cached = await cache.match(cacheRequest);
    if (!cached) return null;

    // Re-attach fresh CORS headers for the current request origin
    const headers = new Headers(cached.headers);
    const cors = buildCorsHeaders(origin);
    for (const [k, v] of Object.entries(cors)) {
        headers.set(k, v);
    }
    return new Response(cached.body, {
        status: cached.status,
        headers
    });
}

function cacheAndRespond(cacheKeyUrl, data, ttlSeconds, origin, ctx) {
    const res = jsonResponse(data, origin, {
        'Cache-Control': `public, max-age=${ttlSeconds}`
    });

    if (data) {
        const cache = caches.default;
        const cacheRequest = new Request(cacheKeyUrl, { method: 'GET' });
        ctx.waitUntil(cache.put(cacheRequest, res.clone()));
    }

    return res;
}

// =================== LOGIC FUNCTIONS ===================

async function serveDiscover(requestUrl, page, type, origin, ctx) {
    const cacheKeyUrl = `https://cache.internal/disc_${type}_${page}?${requestUrl.searchParams.toString()}`;
    const cached = await getCachedResponse(cacheKeyUrl, origin);
    if (cached) return cached;

    const endpoint = type === 'tv' ? '/discover/tv' : '/discover/movie';
    const params = {
        api_key: TMDB_API_KEY,
        page,
        language: 'en-US',
        sort_by: requestUrl.searchParams.get('sort') ?? 'popularity.desc',
        include_adult: 'false',
        with_genres: requestUrl.searchParams.get('genre') ?? ''
    };

    const year = requestUrl.searchParams.get('year');
    if (year) {
        if (type === 'tv') params.first_air_date_year = year;
        else params.primary_release_year = year;
    }

    const lang = requestUrl.searchParams.get('lang');
    if (lang) {
        params.with_original_language = lang;
    }

    const data = await fetchAPI(endpoint, params);
    return cacheAndRespond(cacheKeyUrl, data, 3600, origin, ctx);
}

async function serveSearch(query, origin) {
    const data = await fetchAPI('/search/multi', {
        api_key: TMDB_API_KEY,
        query,
        include_adult: 'false'
    });

    if (data && Array.isArray(data.results)) {
        data.results = data.results.filter(
            (item) => item && (item.media_type === 'movie' || item.media_type === 'tv')
        );
    }

    return jsonResponse(data, origin);
}

async function serveDetails(requestUrl, id, type, origin, ctx) {
    const cacheKeyUrl = `https://cache.internal/det_${type}_${id}`;
    const cached = await getCachedResponse(cacheKeyUrl, origin);
    if (cached) return cached;

    const endpoint = type === 'tv' ? `/tv/${id}` : `/movie/${id}`;
    const data = await fetchAPI(endpoint, {
        api_key: TMDB_API_KEY,
        append_to_response: 'videos,credits,similar,recommendations'
    });

    return cacheAndRespond(cacheKeyUrl, data, 86400, origin, ctx);
}

async function serveSeasonDetails(requestUrl, id, season, origin, ctx) {
    const cacheKeyUrl = `https://cache.internal/sea_${id}_${season}`;
    const cached = await getCachedResponse(cacheKeyUrl, origin);
    if (cached) return cached;

    const data = await fetchAPI(`/tv/${id}/season/${season}`, {
        api_key: TMDB_API_KEY
    });

    return cacheAndRespond(cacheKeyUrl, data, 86400, origin, ctx);
}

// *** THE MONEY MAKER: V3.0 STREAMING LOGIC ***
async function serveStreamSources(id, type, season, episode, lang, origin) {
    // 1. Fetch External IDs (We need IMDB ID for 2Embed/GoDrive)
    const externalIds = await fetchAPI(`/${type}/${id}/external_ids`, {
        api_key: TMDB_API_KEY
    });
    const imdbId = externalIds?.imdb_id ?? null;

    const servers = [];

    // --- SERVER: VidSrc (Reliable, uses TMDB) ---
    let url1 =
        'https://vidsrc.me/embed/' +
        (type === 'tv' ? `tv/${id}/${season}/${episode}` : `movie/${id}`);
    if (lang) url1 += `?ds_lang=${encodeURIComponent(lang)}`;
    const vidsrcServer = {
        label: 'Fast HD',
        icon: '🚀',
        data: toBase64(url1)
    };

    // --- SERVER: VidSrc.wtf / Viduki (Multi-Language & Multi-Source) ---
    const urlMultiWtf =
        type === 'tv'
            ? `https://vidsrc.wtf/api/2/tv/?id=${id}&s=${season}&e=${episode}`
            : `https://vidsrc.wtf/api/2/movie/?id=${id}`;
    const multiLangServer = {
        label: 'Multi-Lang',
        icon: '🌍',
        data: toBase64(urlMultiWtf)
    };

    // --- SERVER: VidFast (Fast Alternative Player + Audio Tracks) ---
    const urlVidFast =
        'https://vidfast.pro/' +
        (type === 'tv' ? `tv/${id}/${season}/${episode}` : `movie/${id}`) +
        '?theme=00ffa3';
    const vidFastServer = {
        label: 'VidFast HD',
        icon: '⚡',
        data: toBase64(urlVidFast)
    };

    // --- SERVER: AutoEmbed (Multi-Source & Language Switcher) ---
    const url4Auto =
        'https://autoembed.co/' +
        (type === 'tv' ? `tv/tmdb/${id}-${season}-${episode}` : `movie/tmdb/${id}`);
    const autoEmbedServer = {
        label: 'AutoEmbed',
        icon: '🌐',
        data: toBase64(url4Auto)
    };

    // Prioritize Multi-Lang & AutoEmbed first when the viewer selected a preferred language
    if (lang) {
        servers.push(multiLangServer, autoEmbedServer, vidsrcServer, vidFastServer);
    } else {
        servers.push(vidsrcServer, vidFastServer, multiLangServer, autoEmbedServer);
    }

    // --- SERVER: SuperEmbed / MultiEmbed ---
    const finalSuperEmbed = await resolveSuperEmbed(imdbId, id, season, episode, type);
    if (finalSuperEmbed) {
        servers.push({
            label: 'SuperEmbed',
            icon: '🎬',
            data: toBase64(finalSuperEmbed)
        });
    } else {
        const multiQs = new URLSearchParams();
        if (imdbId) {
            multiQs.set('video_id', imdbId);
        } else {
            multiQs.set('video_id', id);
            multiQs.set('tmdb', '1');
        }
        if (type === 'tv') {
            multiQs.set('s', season);
            multiQs.set('e', episode);
        }
        servers.push({
            label: 'SuperEmbed',
            icon: '🎬',
            data: toBase64(`https://multiembed.mov/?${multiQs.toString()}`)
        });
    }

    // --- SERVER: 2Embed (Strict IMDB Pattern) ---
    if (imdbId) {
        let url5 = `https://www.2embed.cc/embed/${imdbId}`;
        if (type === 'tv') url5 += `?s=${season}&e=${episode}`;
        servers.push({
            label: 'Stable',
            icon: '🛡️',
            data: toBase64(url5)
        });
    }

    // Add numbered Server 1..N prefix cleanly regardless of ordering
    const numberedServers = servers.map((s, idx) => ({
        ...s,
        label: `Server ${idx + 1} (${s.label})`
    }));

    return jsonResponse(
        {
            status: 'success',
            type,
            imdb_id: imdbId,
            preferred_lang: lang || null,
            servers: numberedServers
        },
        origin
    );
}

// --- HELPER: Resolve SuperEmbed via fetch ---
async function resolveSuperEmbed(imdb, tmdb, s, e, type) {
    if (!imdb && !tmdb) return null;

    const qs = new URLSearchParams();
    if (imdb) {
        qs.set('video_id', imdb);
        if (tmdb) qs.set('tmdb', tmdb);
    } else {
        qs.set('video_id', tmdb);
        qs.set('tmdb', '1');
    }
    qs.set('player_sources_toggle_type', '2');
    if (type === 'tv') {
        qs.set('s', s);
        qs.set('e', e);
    }

    const target = `https://getsuperembed.link/?${qs.toString()}`;

    try {
        const res = await fetch(target, {
            method: 'GET',
            redirect: 'follow',
            signal: AbortSignal.timeout(3000),
            headers: {
                'User-Agent':
                    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
            }
        });

        const finalUrl = res.url;
        if (finalUrl && finalUrl !== target) {
            new URL(finalUrl);
            return finalUrl;
        }

        // getsuperembed.link returns the resolved player URL in the plain-text body
        const body = (await res.text()).trim();
        if (res.ok && /^https?:\/\/\S+$/i.test(body)) {
            new URL(body);
            return body;
        }
    } catch {
        return null;
    }

    return null;
}

async function fetchAPI(endpoint, params) {
    const qs = new URLSearchParams();
    for (const [key, value] of Object.entries(params)) {
        if (value !== null && value !== undefined) {
            qs.set(key, String(value));
        }
    }

    const url = `${TMDB_BASE_URL}${endpoint}?${qs.toString()}`;

    try {
        const res = await fetch(url, {
            method: 'GET',
            signal: AbortSignal.timeout(5000)
        });
        const text = await res.text();
        return text ? JSON.parse(text) : null;
    } catch {
        return null;
    }
}
