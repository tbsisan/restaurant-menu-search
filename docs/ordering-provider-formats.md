# Recognizing ordering providers in Google discovery

The November and December comparison contains 55 named providers or ordering channels. An organic result, a Google pickup chooser entry and a restaurant website are separate sources. A chooser label can identify a provider even when the restaurant has no identifiable provider-branded search result. Record all corroborating sources on the same restaurant/provider observation.

For each Maps catalog listing the fleet searches for the restaurant name, street and city followed by `order online` (pages 1 and 2), then `delivery` (page 1). Both queries omit the state suffix. Even when the first page identifies the branch, the worker finishes both searches, inspects the branch’s pickup or generic ordering chooser when available, and follows merchant and provider leads. Receipts identify the originating query and page and record when Google offers no verified second page. [Live worker](../external-data/scripts/google_maps_provider_session.py)

The “Google card” column describes saved organic results in the November discovery archives, the 2,039 December Maps-catalog result snapshots and the December search-wording experiment. **Hosted** means a restaurant result on the provider's storefront host was seen for at least one merchant. **Merchant** means the merchant domain appeared and the software needs separate attribution. **Other** identifies a directory, brand, or ambiguous profile. **—** means no example was established in this review. These findings measure neither Google indexing nor current restaurant coverage. A card alone does not establish that its address matches the branch.

[Discovery counts](../external-data/derived-untracked/ordering-provider-comparison/comparison.md) · [Search experiment](../artifacts/google-order-query-comparison-20261207/) · [Provider probe reports](../external-data/menu-scraping/) · [URL rules](../external-data/scripts/discovery_storefronts.py) · [Merchant-page detectors](../external-data/scripts/discovery_ordering_surface.js)

| Provider or channel | Google card | Customer URL or attribution evidence |
|---|---|---|
| DoorDash | Hosted | DoorDash store pages and `order.online/store/…`, including custom subdomains. Caviar is a related consumer channel. |
| Uber Eats | Hosted | Uber Eats restaurant pages and `order.store/store/<name>/<id>`. Postmates is a related consumer channel. |
| Grubhub | Hosted | Grubhub and Seamless restaurant listings. Chain directories do not establish a branch. |
| Toast | Hosted | `order.toasttab.com/online/…`, Toast Local, `toast.app`, `toastweb.com` and merchant `toast.site` sites. Custom checkout evidence includes `payments.toasttab.com`. A table-reservation link is excluded. |
| Clover | Hosted | `clover.com/online-ordering/<merchant>` and `<merchant>.cloveronline.com[/menu/all]`. Tiliani's saved chooser provides the latter form. |
| ActiveMenus | Hosted | Five Star Food Express (`fivestar.express`) and TakeoutStar (`takeoutstar.com`) share the DeliverLogic ordering platform. Discovery records the storefront label and URL. Provider counts group both under ActiveMenus once per restaurant. |
| Square | Hosted | `<merchant>.square.site` and Square-hosted ordering links. On branded sites, the Square Online store-location products request is stronger evidence than a Weebly theme. |
| Slice | Hosted | Restaurant listings on `slicelife.com`. |
| BeyondMenu | Hosted | Restaurant listings on `beyondmenu.com`; generic vendor content does not establish a specific restaurant. |
| SpotOn | Hosted | `o.spoton.com/BL-…` and `order.spoton.com/<restaurant>/<city>/BL-…/pickup`. |
| HungerRush | Hosted | `<merchant>.hungerrush.com`, including B.C.'s Pizza. |
| Menufy | Hosted and merchant | Menufy subdomains and custom sites such as `orderthesushibartaylor.com`. The merchant page can expose a Menufy location context, ordering controls or checkout asset. |
| Cash App | Other | Real Cash App restaurant cards exist. The demonstrated pickup route is `cash.app/$<merchant>/l/<location>/pickup`. A standalone cashtag is ambiguous. |
| SkyTab | Hosted | `online.skytab.com/<location>` and `olo.shift4.com/<32-hex-id>`. The latter belongs to SkyTab. |
| ChowNow | Hosted | `www.chownow.com/order/<brand>/locations/<id>` and `direct.chownow.com/order/…`. |
| EatStreet | Hosted | `eatstreet.com/<city-state>/restaurants/<restaurant>`; Fish Station appeared in the saved results. |
| Del Taco Ordering Channel | Hosted | First-party chain channel at `order.deltaco.com/menu/del-taco-<branch>`. The restaurant's own chooser label and linked checkout establish the channel. |
| Paytronix | Hosted | `<merchant>.orderexperience.net/locations` and `/<location-id>/menu`, including Captain Jay's and Zo's Good Burger. A location chooser still needs branch verification. |
| MealKeyway | Hosted | `order.mealkeyway.com/customer/release/index?mid=<merchant>`. |
| Appfront | Hosted | `<brand>.appfront.app/order/?branchId=…`. On a custom domain, look for both the Appfront branch-availability service and the ordering page's Gatsby catalog request. |
| Black & Mobile | — | The chooser supplied `app.blackandmobile.com/marketplace/merchants/<id>`. The previous probe encountered HTTP 503. Recognizing a URL does not verify current availability. |
| FromTheRestaurant | Hosted | `fromtherestaurant.com/<merchant>/menu/<address>/`; saved menus identify FOX Ordering. Location directories require a branch selection. |
| Allset | Hosted | `allsetnow.com/restaurant/<slug-id>`. Fish Station appeared organically. |
| FoodTec Solutions | Hosted | `<merchant>.foodtecsolutions.com[/ordering/home]`. Benito's appeared organically. Tiffany's Flat Rock and Carleton have different ordering hosts. |
| OrderingHere | Merchant | A chooser supplied `24onlinetogo.com/ordering/restaurant/menu?restaurant_uid=…`. Rocky's appears on its own domain and links to `/order`; its support email refers to OrderingHere. Its saved site configuration explicitly sets the order button to `https://order.ressto.co/rockys-chinese-restaurant`. The parser recognizes **Ressto** independently of the historical OrderingHere chooser label. [Ressto](https://ressto.co/) |
| Thanx | Hosted | `order.thanx.com/<brand>?location=<id>`. A brand can have multiple locations. |
| EzOrderNow | Hosted | `ezordernow.com/<restaurant-slug-and-id>`, including Crafty Crab Allen Park. |
| Heartland Restaurant | Hosted | `<merchant>.hrpos.heartland.us/menu`. Some Google cards say “Online Ordering by Genius” or “Global Payments.” Use the ordering host, independent of the card's publisher name. |
| Olo | — | Logan's uses `orders.logansroadhouse.com/menu/<branch>` with the Olo storefront application at `serve-next.olo.com`. Provider-hosted Olo links also occur. |
| Blizzfull | Hosted | `<merchant>.blizzfull.com/`. Sukho Thai and Thai Metro Bistro had restaurant cards. |
| Go Halal Food | — | The Great Commoner's chooser exposed `gohalalfood.com/restaurant/<state>/<city>/<merchant>/<uuid>`. |
| Rezku | Hosted | `order.rezku.com/<restaurant>`, including Maria's Mexican Grill. |
| Aloha Online Ordering | Hosted | `<merchant>.alohaorderonline.com/` and `/StartOrder.aspx`; The Broadcast Booth had a card titled “The Broadcast Booth Menu.” |
| Per Diem | — | `<merchant>.order.tryperdiem.com/?locationId=…`; observed for Amo Sami's. |
| SnappyEats | — | `snappyeats.com/Order/menudetail.aspx?restaurantID=<id>`. Tubby's official branch list links some locations to SnappyEats and others to Heartland. [Branch directory](https://www.tubbys.com/locations/) · [Clawson ordering page](https://www.snappyeats.com/Order/menudetail.aspx?restaurantID=1182) |
| Craver | — | `<merchant>.craverapp.com`; Density Desserts' chooser supplied the merchant subdomain with explicit default port 443. |
| The Jagged Fork | Merchant | Merchant ordering channel. Its homepage links to `jagged-fork.curated.menu`. Keep the checkout domain when the underlying vendor is unverified. |
| ToGo Order | — | Bangkok 96 had `togoorder.com/web/2498`. |
| CAKE | Hosted | `orders.cake.net/<numeric-id>`. The saved experiment included a Wings of Montgomery card. [Example merchant checkout](https://orders.cake.net/11575878) |
| GloriaFood | — | `restaurantlogin.com/ordering/restaurant/menu?restaurant_uid=…`, equivalent FoodBooking paths and `foodbooking.com/api/fb/<id>`. An embedded ordering button with restaurant ID plus the GloriaFood loader can identify a custom site. [Widget instructions](https://www.gloriafood.com/restaurant-ideas/instructions) |
| Incentivio | — | `order.incentivio.com/c/<brand>` and `/c/<brand>/locations/<branch>`. Signup and gift-card routes have different purposes. [Vendor URL guide](https://incentivio.zendesk.com/hc/en-us/articles/360033619011-URLs-for-Web-Ordering-Sign-up-and-Gift-Cards) |
| NetWaiter | Other | Restaurant subdomains frequently show directory pages with hours or reviews. On Mati's Deli's menu the cart linked to `matisdeli.netwaiter.com/dearborn/order/placeorder/`. Check for that branch's ordering route. |
| RestaurantDirect | — | EatStreet's direct-ordering brand has hosted numeric routes at `direct.restaurant/<id>`. On a custom checkout, recognize the RestaurantDirect order notice together with the EatStreet payment credit and checkout control. The signature comes from the hosted example; an independent-domain fixture is still outstanding. [RestaurantDirect](https://direct.restaurant/) · [Hosted example](https://direct.restaurant/90710) |
| SpotHopper | Merchant | La Noria's Order Online control links to `tmt.spotapps.co/ordering-menu?spot_id=…&destination=order`. Other SpotHopper links can be jobs, marketing or a read-only menu. [La Noria](https://lanoriabistro.com/) |
| TakeOut7 | Hosted | `<merchant>.takeout7.com`, including Champions Sports Grill. |
| TapMango | — | `order.tapmango.com/merchant/<uuid>/<location-id>`; the Playa Bowls receipt includes the ordering URL. |
| Touchpoint | — | `<merchant>.touchpoint.io/home/`; Chicken Shack Brownstown's discovery recorded this route. |
| Wix | Merchant | Kumkum's custom-domain ordering document loads Wix's specific `restaurants-orders-ooi/…/OnlineOrdersViewerWidget…` bundle. A Wix-built marketing homepage is insufficient. [Kumkum ordering page](https://www.kumkumcatering.com/online-ordering-ordering-page-1) |
| Owner | Merchant | Mi Pueblo had an organic result on `mipueblorestaurant.com`. A merchant checkout link plus the attributed Owner footer identifies it; the ordering document can also expose Owner's `MenuIsland` and footer together. |
| CookieChimp | — | SNOWFOX had an order link and an unrelated “Powered by CookieChimp” credit. Cookie consent software is excluded from automated checkout attribution. |
| Dinevate US | — | `onlineorderforrestaurants.com/restaurants/<id>/online-order/` or a custom host such as `seminolesubs.com`. On a custom site verify the merchant-specific path plus the Dinevate credit or the location's availability request. |
| KwickPOS | Hosted | `<merchant>.kwickmenu.com/`; Gus & Us Grill and Drinks Saloon appeared organically. The central state directory provides no branch evidence. |
| Priority Commerce | — | `<merchant>.e-tab.com/<merchant>/venue/<id>/menu`. Pita To Go's August 12 pickup record supplied this URL, and the November 17 menu probe verified the venue. The December 6 pickup chooser listed `disoo.com`. Dates are local to Michigan. |
| SKIP | Other | The historical example is Stacked Pancake & Breakfast House in Amherstburg, Ontario. Branches have `skipthedishes.com/<restaurant-slug>` pages. The archived Tim Hortons card is a brand directory. |
| Zay-OS | Merchant | Blazin' Shawarma's merchant domain links to `/brand-order` and explicitly credits Zay-OS with a link to `zay-os.com`. |

## Provider names and checkout URLs

Count the provider once per restaurant. For a domain used as a provider label, discovery groups subdomains under the registrable domain using the system’s offline Public Suffix List (libpsl). It keeps the exact branch URL and the label from each source. Pita To Go’s Google picker listed `disoo.com` and its homepage linked to `order.disoo.com/store/<id>`. Both identify Disoo. [Pita To Go](https://pitatogolp.com/) · [Combined evidence](../artifacts/longtail-provider-search-20261208/pita-disoo-combined/result.json)

Amo Sami’s homepage links **Start Your Order** directly to Per Diem. A homepage-only worker test found the provider without any Google results or picker entries. The franchise page was the result Google returned on page two of the earlier search experiment. [Homepage](https://amosamis.com/) · [Homepage-only capture](../artifacts/longtail-provider-search-20261208/amo-homepage-only/result.json)

## How to interpret coverage

On the **2,039 December saved Google result snapshots alone**, the route rules identified 3 branch/provider pairs from the card itself and another 25 distinct branch/provider leads that needed their landing page verified. The 3 were two Blizzfull branches and one Paytronix branch. The most frequent leads were NetWaiter (9), KwickPOS (4), EatStreet (3) and FromTheRestaurant (3). This count includes the new route families above. It excludes Google chooser entries, other providers handled by the existing parser, and merchant-site detections. It measures evidence available in the saved snapshots; it is not an estimate of provider prevalence.

When Google displays a host and conceals the actual URL behind a signed redirect, preserve the result as a lead. Confirm the customer ordering route and branch before counting it. On a merchant website first inspect the selected order link or embedded ordering application. One same-merchant checkout navigation can expose evidence missing from the homepage. Attribution records retain the matching Google query or merchant page. Generic merchant checkouts can still be recorded under the restaurant's domain.

A saved link establishes the ordering source the restaurant presented. Whether it accepts orders today, offers pickup at a particular time, or still uses an old provider requires a separate check. No historical provider counts were rewritten.
