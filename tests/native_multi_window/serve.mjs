// Run the project's normal desktop dev server, attaching only a test observer.
import {readFileSync} from 'node:fs';
const {createServer} = await import(new URL('../../console/node_modules/vite/dist/node/index.js', import.meta.url));
const script = readFileSync(new URL('probe.js',import.meta.url),'utf8');
const vite = await createServer({
  root:process.cwd(), mode:'tauri',
  server:{host:'localhost',port:5173,strictPort:true,proxy:{'/__multi_window_acceptance':process.env.PROBE_ORIGIN}},
  plugins:[{name:'window-test-observer',transformIndexHtml(){return [{tag:'script',attrs:{type:'module'},children:script,injectTo:'body'}]}}]
});
await vite.listen();vite.printUrls();
