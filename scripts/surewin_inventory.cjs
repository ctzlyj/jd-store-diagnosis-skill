'use strict';
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');

const transportPath = fs.existsSync(path.join(__dirname, 'inspection', 'transport.cjs'))
  ? './inspection/transport.cjs' : './transport.cjs';
const { createOfficialInvoker, readIdentity, readPages, assertSuccess, responseRows } = require(transportPath);

async function inventory({profile, shopId, shopName}, underlying) {
  const invoke = underlying || createOfficialInvoker({cliPath: process.env.JDO_CLI_PATH ||
    path.join(os.homedir(), '.jdo-cli', 'bin', process.platform === 'win32' ? 'jdo-cli.exe' : 'jdo-cli')});
  let calls = 0;
  const counted = async (api, params, selectedProfile) => {
    calls += 1;
    const reply = await invoke(api, params, selectedProfile);
    if (reply?.errorList?.length) throw new Error('OFFICIAL_READ_REJECTED');
    return reply;
  };
  const shop = await readIdentity(counted, profile);
  if (shop.shopId !== shopId || shop.shopName !== shopName) throw new Error('SHOP_IDENTITY_MISMATCH');
  const api = 'GET.sp-product.v0.products';
  let collected, error;
  try {
    collected = await readPages(async (name, params) => {
      const result = assertSuccess(await counted(name, params, profile));
      const meta = result?.paginationData || {};
      const rows = responseRows(result);
      if (!/^\d+$/.test(String(meta.totalItems ?? '')) ||
          Number(meta.currentPage ?? meta.pageNum ?? params.page) !== params.page ||
          rows.length !== Math.min(params.pageSize, Math.max(0, Number(meta.totalItems) - (params.page - 1)*params.pageSize)) ||
          new Set(rows.map(r => String(r?.productId))).size !== rows.length || rows.some(r =>
              !/^[1-9]\d*$/.test(String(r?.productId ?? '')) ||
              (typeof r.productId === 'number' && !Number.isSafeInteger(r.productId)) ||
              String(r.productStatus) !== '103' || !String(r.productName || '').trim() ||
              (r.shopId != null && String(r.shopId) !== shop.shopId) ||
              (r.venderId != null && String(r.venderId) !== shop.venderId))) throw new Error('UNVERIFIED_PRODUCT_PAGE');
      return result;
    }, api, {scopeSet:['productId','productName','productStatus'],productStatusList:[103],
      sortBy:'created',sortType:'asc'}, {pageSize:100, idKey:'productId', maxItems:100000});
  } catch (e) {
    collected = {rows:e.partialRows || [], complete:false, reportedTotal:e.reportedTotal ?? null};
    error = /^[A-Z_]+$/.test(e.message) ? e.message : 'INVENTORY_PARTIAL';
  }
  const current = await readIdentity(counted, profile);
  if (current.shopId !== shop.shopId || current.venderId !== shop.venderId || current.shopName !== shop.shopName) {
    throw new Error('SHOP_IDENTITY_CHANGED');
  }
  return {shop:{...shop,profile}, complete:collected.complete, reportedTotal:collected.reportedTotal,
    rows:collected.rows.map(r => ({spuId:String(r.productId),title:String(r.productName)})),
    officialCalls:calls, error, observedAt:new Date().toISOString()};
}

if (require.main === module) {
  const [profile,shopId,shopName] = process.argv.slice(2);
  inventory({profile,shopId,shopName}).then(data => console.log(JSON.stringify(data))).catch(err => {
    console.error(/^[A-Z_]+$/.test(err.message) ? err.message : 'OFFICIAL_INVENTORY_UNAVAILABLE');
    process.exitCode = 2;
  });
}
module.exports = {inventory};
