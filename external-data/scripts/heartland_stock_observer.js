(() => {
  if (window.__heartlandMenuEvidence) return true;
  const endpoint = 'https://online.hrpos.heartland.us/itemStock';
  const nativeFetch = window.fetch;
  const evidence = {stock:null, revision:0};
  window.__heartlandMenuEvidence = evidence;
  window.fetch = function(input, options) {
    const result = Reflect.apply(nativeFetch, this, [input, options]);
    const url = typeof input === 'string' ? input : input?.url;
    const method = options?.method || input?.method || 'GET';
    if (url === endpoint && method.toUpperCase() === 'POST') {
      const revision = ++evidence.revision;
      result.then(response => {
        if (response.url !== endpoint || !response.ok) return;
        return response.clone().json().then(body => {
          if (revision === evidence.revision && body?.status === 'ok' && Array.isArray(body.payload)) {
            evidence.stock = {url:endpoint, status:response.status, revision, finished_at:new Date().toISOString(),
              source:{status:'ok', payload:body.payload.map(row=>({ItemID:row.ItemID, Stock:row.Stock, Type:row.Type}))}};
          }
        });
      }).catch(() => {});
    }
    return result;
  };
  return true;
})()
