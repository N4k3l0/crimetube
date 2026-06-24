import { Composition } from "remotion";
import { DocumentaryComposition } from "./DocumentaryComposition";

export const RemotionRoot: React.FC = () => {
  return (
    <Composition
      id="Documentary"
      component={DocumentaryComposition}
      durationInFrames={30 * 60 * 25} // placeholder — calculated from config
      fps={30}
      width={1920}
      height={1080}
      defaultProps={{
        config: null as any,
      }}
      calculateMetadata={async ({ props }) => {
        // Props may be { config: {...} } or the config object directly
        const config = props.config || props;
        if (!config || !config.fps) return {};
        const fps = config.fps || 30;

        let totalDuration: number;
        if (config.base_video) {
          // Base video mode — use music tracks end time or fallback to 20 minutes
          const musicEnds = (config.audio?.music_tracks || []).map((t: any) => t.end_s || 0);
          const maxEnd = musicEnds.length > 0 ? Math.max(...musicEnds) : 0;
          totalDuration = maxEnd > 0 ? maxEnd + 20 : 20 * 60; // add 20s for end screen
        } else {
          // Clip assembly mode — sum scene durations
          totalDuration = (config.scenes || []).reduce(
            (sum: number, s: any) => sum + (s.duration_s || 0),
            0
          );
        }

        return {
          durationInFrames: Math.max(1, Math.ceil(totalDuration * fps)),
          fps,
          width: config.width || 1920,
          height: config.height || 1080,
        };
      }}
    />
  );
};
