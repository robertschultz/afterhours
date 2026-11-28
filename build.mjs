import {build} from 'esbuild';
await build({entryPoints:['src/hyphy_engine/web/director-sdk.js'],bundle:true,format:'esm',platform:'browser',target:['safari17','chrome120'],outfile:'src/hyphy_engine/web/vendor/director-sdk.js',legalComments:'linked',minify:true});
