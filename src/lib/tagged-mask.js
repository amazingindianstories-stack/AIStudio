/** Quote metadata excludes binary masks; submission validates their exact bytes separately. */
export function taggedMaskQuoteRequest(state) {
  if (state.mode !== 'image' || !state.imageMask?.regions) return null;
  const body = { model: state.model, prompt: state.prompt?.trim() || 'Mask edit',
    aspectRatio: state.aspectRatio, resolution: state.resolution,
    projectId: state.activeProjectId || undefined,
    imageBackground: state.imageBackground,
    imageGenerationOptions: state.imageGenerationOptions,
    imageReferenceFiles: state.imageReferenceFiles,
    imageMask: { baseImage: 'quote-base', regions: state.imageMask.regions.map(({ tag, instruction }) => ({ tag, instruction, mask: 'quote-mask' })) } };
  const batch = Math.min(4, Math.max(1, state.batchCount || 1));
  return { body, batch, key: JSON.stringify([body, batch, state.currentUser?.id]) };
}
