import { recordView } from "./_count.js";

export async function onRequestPost(context) {
  try {
    await recordView(context);
  } catch {}
  return new Response(null, { status: 204 });
}
