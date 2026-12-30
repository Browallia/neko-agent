import { resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { atRule, parse, type AtRule, type ChildNode, type Plugin as PostcssPlugin } from "postcss";
import type { Plugin as VitePlugin } from "vite";

const layers = ["neko.tokens", "neko.base", "neko.theme", "neko.guard"];
const layerOrder = layers.join(", ");
const norm = (p: string) => process.platform === "win32" ? resolve(p).toLowerCase() : resolve(p);
const tokensFile = norm(fileURLToPath(new URL("../src/styles/tokens.css", import.meta.url)));
const guardFile = norm(fileURLToPath(new URL("../src/styles/guard.css", import.meta.url)));

function wrapCssInLayers(): PostcssPlugin {
  return {
    postcssPlugin: "neko-css-layers",
    // Vite resolves @import and asset URLs before this hook. Imported nodes
    // retain their source paths, so each lands in its own layer.
    OnceExit(root) {
      let block: AtRule | undefined;
      for (const node of [...root.nodes]) {
        if (node.type === "atrule" && ["charset", "import", "namespace", "layer"].includes(node.name)) {
          throw node.error(`Unexpected top-level @${node.name} in layered CSS`);
        }
        const source = node.source?.input.file;
        const file = source && norm(source);
        const layer = file === tokensFile ? "neko.tokens" : file === guardFile ? "neko.guard" : "neko.base";
        if (block?.params !== layer) {
          block = atRule({ name: "layer", params: layer });
          root.insertBefore(node, block);
        }
        block.append(node);
      }
      root.prepend(atRule({ name: "layer", params: layerOrder }));
    },
  };
}

function isLayerOrder(node: ChildNode) {
  return node.type === "atrule" && node.name === "layer" && !node.nodes &&
    node.params.split(",").map(name => name.trim()).join(", ") === layerOrder;
}

export function nekoCssLayers(): VitePlugin {
  return {
    name: "neko-css-layers",
    config: () => ({ css: { postcss: { plugins: [wrapCssInLayers()] } } }),
    generateBundle: {
      order: "post",
      handler(_options, bundle) {
        for (const asset of Object.values(bundle)) {
          if (asset.type !== "asset" || !asset.fileName.endsWith(".css")) continue;
          const source = typeof asset.source === "string" ? asset.source : new TextDecoder().decode(asset.source);
          const rules = parse(source, { from: asset.fileName }).nodes.filter(node => node.type !== "comment");
          if (!rules.length || !isLayerOrder(rules[0])) {
            this.error(`${asset.fileName} must start with @layer ${layerOrder};`);
          }
          for (const rule of rules) {
            if (isLayerOrder(rule)) continue;
            if (rule.type !== "atrule" || rule.name !== "layer" || !rule.nodes || !layers.includes(rule.params)) {
              this.error(`${asset.fileName} contains CSS outside the Neko layers`);
            }
            if (rule.params !== "neko.guard") {
              rule.walkDecls(declaration => {
                if (declaration.important) this.error(`${asset.fileName} contains !important outside neko.guard`);
              });
            }
          }
        }
      },
    },
  };
}
