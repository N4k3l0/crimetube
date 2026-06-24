import React from "react";
import {
  AbsoluteFill,
  Sequence,
  staticFile,
  useVideoConfig,
  interpolate,
  useCurrentFrame,
} from "remotion";
import { Audio, Video } from "@remotion/media";
import { AnimatedText } from "./templates/AnimatedText";
import { Counter } from "./templates/Counter";
import { LowerThird } from "./templates/LowerThird";
import { TitleCard } from "./components/TitleCard";
import { EndScreen } from "./components/EndScreen";
import { QuietBeat } from "./components/QuietBeat";
import { ZoomPan } from "./templates/ZoomPan";
import { CameraWrapper } from "./components/CameraWrapper";
import { MediaAnimationWrapper } from "./components/MediaAnimationWrapper";
import { CaptionRenderer } from "./components/CaptionRenderer";

interface SceneConfig {
  fps: number;
  width: number;
  height: number;
  title: string;
  trim_start_offset: number;
  base_video?: string; // Pre-edited video — if set, skips clip assembly
  scenes: Scene[];
  audio: AudioConfig;
  overlays: Overlay[];
}

interface Scene {
  type: "media" | "title_card" | "end_screen" | "quiet_beat";
  source?: string;
  duration_s: number;
  camera_effect?: "zoom-in" | "zoom-out" | "pan-left" | "pan-right" | "ken-burns" | "shake" | "none";
  media_animation?: "ken-burns" | "zoom-in" | "zoom-out" | "pan-left" | "pan-right" | "parallax" | "none";
  camera_intensity?: number;
  beat_index?: number;
  text?: string;
  subtitle?: string;
  hold_last_frame?: boolean;
}

interface MusicTrack {
  file: string;
  start_s: number;
  end_s: number;
  mood: string;
  title: string;
}

interface AudioConfig {
  voiceover: string;
  music: string;
  music_tracks: MusicTrack[];
  music_volume_during_speech: number;
  music_volume_during_gaps: number;
  duck_crossfade_s: number;
  ambient_beds: { file: string; start_s: number; end_s: number; volume: number }[];
  sfx: { file: string; timestamp_s: number; volume: number }[];
}

interface CaptionConfig {
  timestamp_s: number;
  duration_s: number;
  words: { text: string; start: number; end: number }[];
  style?: string;
}

interface Overlay {
  type: "counter" | "lower_third" | "animated_text" | "caption";
  text?: string;
  name?: string;
  title?: string;
  words?: { text: string; start: number; end: number }[];
  value?: number;
  timestamp_s: number;
  duration_s: number;
  style?: string;
}

export const DocumentaryComposition: React.FC<{ config?: SceneConfig; [key: string]: any }> = (
  props,
) => {
  const { fps } = useVideoConfig();
  const frame = useCurrentFrame();

  // Props may be { config: {...} } or the config object directly
  const configProp = props.config || (props.fps ? props as unknown as SceneConfig : null);

  const config: SceneConfig = configProp || {
    fps: 30,
    width: 1920,
    height: 1080,
    title: "",
    trim_start_offset: 0.5,
    scenes: [],
    audio: {
      voiceover: "",
      music: "",
      music_tracks: [],
      music_volume_during_speech: 0.15,
      music_volume_during_gaps: 0.8,
      duck_crossfade_s: 0.8,
      ambient_beds: [],
      sfx: [],
    },
    overlays: [],
  };

  const trimOffset = config.trim_start_offset || 0.5;

  // Build timeline — accumulate frame positions
  let currentFrame = 0;
  const sceneTimeline = config.scenes.map((scene) => {
    const startFrame = currentFrame;
    const durationFrames = Math.ceil(scene.duration_s * fps);
    currentFrame += durationFrames;
    return { ...scene, startFrame, durationFrames };
  });

  // Music ducking — calculate volume based on voiceover presence
  const musicVolume = interpolate(
    frame,
    [0, fps * 3], // Fade in over 3 seconds
    [0, config.audio.music_volume_during_gaps],
    { extrapolateRight: "clamp" }
  );

  return (
    <AbsoluteFill style={{ backgroundColor: "black" }}>
      {/* Layer 1: Video — either pre-edited base video OR assembled clips */}
      {config.base_video ? (
        /* Pre-edited video mode — single video as the base */
        <Video
          src={staticFile(config.base_video)}
          volume={1}
          objectFit="cover"
          style={{ width: "100%", height: "100%" }}
        />
      ) : (
        /* Clip assembly mode — sequence individual clips */
        sceneTimeline.map((scene, i) => (
          <Sequence
            key={i}
            from={scene.startFrame}
            durationInFrames={scene.durationFrames}
          >
            {scene.type === "title_card" && (
              <TitleCard
                text={scene.text || config.title}
                subtitle={scene.subtitle || "A Crimetube Documentary"}
              />
            )}
            {scene.type === "end_screen" && <EndScreen />}
            {scene.type === "quiet_beat" && (
              <QuietBeat holdLastFrame={scene.hold_last_frame} />
            )}
            {scene.type === "media" && scene.source && (
              <Video
                src={staticFile(scene.source)}
                trimBefore={Math.floor(trimOffset * fps)}
                volume={0}
                objectFit="cover"
          style={{ width: "100%", height: "100%" }}
              />
            )}
          </Sequence>
        ))
      )}

      {/* Layer 2: Voiceover */}
      {config.audio.voiceover && (
        <Audio src={staticFile(config.audio.voiceover)} volume={1} />
      )}

      {/* Layer 3: Background music — either single track or mood-matched tracks */}
      {config.audio.music && (
        <Audio
          src={staticFile(config.audio.music)}
          volume={config.audio.music_volume_during_speech}
          loop
        />
      )}
      {config.audio.music_tracks && config.audio.music_tracks.map((track, i) => (
        <Sequence
          key={`music-${i}`}
          from={Math.floor(track.start_s * fps)}
          durationInFrames={Math.ceil((track.end_s - track.start_s) * fps)}
        >
          <Audio
            src={staticFile(track.file)}
            volume={config.audio.music_volume_during_speech}
            loop
          />
        </Sequence>
      ))}

      {/* Layer 4: Ambient sound beds */}
      {config.audio.ambient_beds.map((bed, i) => (
        <Sequence
          key={`amb-${i}`}
          from={Math.floor(bed.start_s * fps)}
          durationInFrames={Math.ceil((bed.end_s - bed.start_s) * fps)}
        >
          <Audio src={staticFile(bed.file)} volume={bed.volume} loop />
        </Sequence>
      ))}

      {/* Layer 5: SFX */}
      {config.audio.sfx.map((sfx, i) => (
        <Sequence key={`sfx-${i}`} from={Math.floor(sfx.timestamp_s * fps)}>
          <Audio src={staticFile(sfx.file)} volume={sfx.volume} />
        </Sequence>
      ))}

      {/* Layer 6: Text overlays */}
      {config.overlays.map((overlay, i) => (
        <Sequence
          key={`ovl-${i}`}
          from={Math.floor(overlay.timestamp_s * fps)}
          durationInFrames={Math.ceil(overlay.duration_s * fps)}
        >
          {overlay.type === "counter" && (
            <Counter
              value={overlay.value || 0}
              prefix={overlay.text?.includes("$") ? "$" : ""}
              label={overlay.text || ""}
              style="gradient"
            />
          )}
          {overlay.type === "lower_third" && (
            <LowerThird
              name={overlay.name || ""}
              title={overlay.title}
              style="news"
            />
          )}
          {overlay.type === "animated_text" && (
            <AnimatedText
              text={overlay.text || ""}
              style={(overlay.style as any) || "bounce"}
              position="center"
            />
          )}
          {overlay.type === "caption" && overlay.words && (
            <CaptionRenderer
              words={overlay.words}
              style={{ animation: "karaoke", position: "bottom" }}
            />
          )}
        </Sequence>
      ))}
    </AbsoluteFill>
  );
};
