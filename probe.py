import json, time, urllib.request, urllib.error
SHOPS = ["www.tfoa.eu","kamerastore.com","linsoul.com","triathlonstore.fr","happyangler.com","kiichin.com",
         "www.voltmusicstore.com","soundgas.com","bernalcutlery.com","hitohira-japan.com","www.keychron.com","www.analoguewonderland.co.uk"]
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
ok = 0
for d in SHOPS:
    try:
        r = urllib.request.urlopen(urllib.request.Request(f"https://{d}/products.json?limit=250&page=1", headers={"User-Agent": UA, "Accept": "application/json"}), timeout=25)
        n = len(json.loads(r.read()).get("products", [])); ok += 1
        print(d, "OK", n, flush=True)
    except urllib.error.HTTPError as e:
        print(d, "HTTP", e.code, flush=True)
    except Exception as e:
        print(d, "ERR", str(e)[:60], flush=True)
    time.sleep(2)
print(f"RESULTAT {ok}/{len(SHOPS)}")
