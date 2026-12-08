class APIClient {
    constructor() {
        this.baseURL = '';
        this.cache = new Map();
        this.pendingRequests = new Map();
        this.CACHE_DURATION = 5 * 60 * 1000;
        this.SEARCH_CACHE_DURATION = 15 * 60 * 1000;
    }

    async request(endpoint, options = {}) {
        const method = options.method || 'GET';
        const cacheKey = `${method}:${endpoint}`;
        const useCache = options.cache !== false && method === 'GET';

        const isSearchRequest = endpoint.includes('/api/search/');
        const cacheDuration = isSearchRequest ? this.SEARCH_CACHE_DURATION : this.CACHE_DURATION;

        if (useCache && this.cache.has(cacheKey)) {
            const cached = this.cache.get(cacheKey);
            const age = Date.now() - cached.timestamp;
            if (age < cacheDuration) {
                console.log(`[API Client] Cache hit for ${endpoint} (${Math.floor(age / 1000)}s old)`);
                return cached.data;
            } else {
                console.log(`[API Client] Cache expired for ${endpoint}`);
                this.cache.delete(cacheKey);
            }
        }

        if (useCache && this.pendingRequests.has(cacheKey)) {
            console.log(`[API Client] In-flight dedup hit for ${endpoint}`);
            return this.pendingRequests.get(cacheKey);
        }

        const promise = this._performRequest(endpoint, options, { method, cacheKey, useCache });

        if (useCache) {
            this.pendingRequests.set(cacheKey, promise);
            promise.finally(() => {
                if (this.pendingRequests.get(cacheKey) === promise) {
                    this.pendingRequests.delete(cacheKey);
                }
            });
        }

        return promise;
    }

    async _performRequest(endpoint, options, ctx) {
        const { method, cacheKey, useCache } = ctx;

        console.log('[API Client] request called for:', endpoint);

        const url = endpoint.startsWith('/') ? endpoint : `/${endpoint}`;
        const headers = {
            'Content-Type': 'application/json',
            ...options.headers
        };

        const finalOptions = {
            ...options,
            method,
            headers
        };

        console.log('[API Client] Making request to:', url);

        let response = await fetch(url, finalOptions);
        console.log('[API Client] Response status:', response.status);

        if (!response.ok) {
            const errorText = await response.text();
            console.error('[API Client] Request failed:', response.status, errorText);
            throw new Error(`API request failed: ${response.status} - ${errorText}`);
        }

        const data = await response.json();

        if (useCache) {
            this.cache.set(cacheKey, {
                data: data,
                timestamp: Date.now()
            });
            console.log(`[API Client] Cached response for ${endpoint}`);
        }

        return data;
    }

    async searchPlayers(nickname) {
        return this.request(`/api/search/${encodeURIComponent(nickname)}`);
    }

    async getPlayer(uid) {
        return this.request(`/api/player/${uid}`);
    }

    async getPlayerGames(uid, { offset = 0 } = {}) {
        return this.request(`/api/player/${uid}/games${offset ? `?offset=${offset}` : ''}`);
    }

    async getStats() {
        return this.request('/api/stats', { auth: false });
    }

    // Players whose nick holds q, for search boxes: up to 25 hits. With
    // clanId the hits are members of that squadron, q can be empty and
    // limit goes up to 100.
    async findPlayers(q, { limit = 20, clanId = null } = {}) {
        const params = new URLSearchParams({ limit: String(limit) });
        if (q) params.set('q', q);
        if (clanId != null) params.set('clan_id', String(clanId));
        const data = await this.request(`/api/players/search?${params}`);
        return data.results || [];
    }

    // One row for each vehicle, or for one vehicle with vehicleInternal.
    async getVehicleTotals(vehicleInternal = null) {
        const params = new URLSearchParams({ group: 'vehicle' });
        if (vehicleInternal) params.set('vehicle_internal', vehicleInternal);
        return this.requestWithSWR(`/api/leaderboard/vehicles?${params}`);
    }

    async getSquadronLeaderboard(useStaleWhileRevalidate = true) {
        return this.requestWithSWR('/api/leaderboard/squadrons', useStaleWhileRevalidate);
    }

    // Roster stats and summary; the per-vehicle list is left out.
    async getSquadronDetails(squadronName, startDate, endDate) {
        const params = new URLSearchParams({ vehicles: '0' });
        if (startDate) params.append('start_date', startDate.toISOString());
        if (endDate) params.append('end_date', endDate.toISOString());
        return this.request(`/api/squadrons/${encodeURIComponent(squadronName)}?${params}`);
    }

    async getSquadronGames(squadronName, startDate, endDate, { offset = 0 } = {}) {
        let endpoint = `/api/squadrons/${encodeURIComponent(squadronName)}/games`;
        const params = new URLSearchParams();
        if (startDate) params.append('start_date', startDate.toISOString());
        if (endDate) params.append('end_date', endDate.toISOString());
        if (offset) params.append('offset', String(offset));
        if ([...params].length) endpoint += '?' + params.toString();
        return this.request(endpoint);
    }

    async getLeaderboardStats(useStaleWhileRevalidate = true) {
        return this.requestWithSWR('/api/leaderboard/stats', useStaleWhileRevalidate);
    }

    async requestWithSWR(endpoint, useSWR = true) {
        const cacheKey = `GET:${endpoint}`;

        if (useSWR && this.cache.has(cacheKey)) {
            const cached = this.cache.get(cacheKey);
            const age = Date.now() - cached.timestamp;

            if (age >= this.CACHE_DURATION && age < 10 * 60 * 1000) {
                console.log(`[API Client] SWR: Returning stale data and revalidating ${endpoint}`);
                this.request(endpoint).catch(err => {
                    console.error('[API Client] SWR background fetch failed:', err);
                });
                return cached.data;
            }
        }

        return this.request(endpoint);
    }

    async getVehicleIcons() {
        return this.request('/api/vehicle-icons');
    }

    async getMatch(sessionId) {
        return this.request(`/api/match/${sessionId}`);
    }

    async getMatchReplay(sessionId) {
        return this.request(`/api/match/${sessionId}/replay`);
    }

    async searchGames(params = {}) {
        const queryParams = new URLSearchParams();
        if (params.player) queryParams.append('player', params.player);
        if (params.map) queryParams.append('map', params.map);
        if (params.squadron) queryParams.append('squadron', params.squadron);
        if (params.time_from) queryParams.append('time_from', params.time_from);
        if (params.time_to) queryParams.append('time_to', params.time_to);
        if (params.limit) queryParams.append('limit', params.limit);
        if (params.players != null) queryParams.append('players', params.players);
        return this.request(`/api/games/search?${queryParams}`);
    }

    async getMaps() {
        return this.request('/api/maps');
    }
}

window.apiClient = new APIClient();

window.ensureAPIClient = async () => {
    if (!window.apiClient) {
        console.error('[API Client] window.apiClient is not defined');
        return false;
    }
    return true;
};