// Paths as rows and headers show them: after an icon, the directory quieter than the name.

import { Folder } from "lucide-react";
import type { ReactNode } from "react";
import { pathParts } from "../../paths";
import { Marked } from "../find/Marked";
import { TextIcon } from "../TextIcon";
import styles from "./Path.module.css";

/**
 * A path after its icon, its directory quieter, unless `whole`, as a chain of directories joined is
 * one name; struck through if deleted; matches found in it marked, in all of it (`marked`). Cut off
 * where narrow: a file's at its end, a directory's at its start, so that its last part, the one it
 * is, stays.
 */
export function Path({
  shown,
  title,
  icon,
  deleted,
  whole,
  marked,
}: {
  shown: string;
  title: string;
  icon: ReactNode;
  deleted?: boolean;
  whole?: boolean;
  marked?: { marks: readonly [number, number][]; current: boolean };
}) {
  const [directory, name] = pathParts(shown);
  return (
    <span className={styles.named}>
      {icon}
      <span
        className={styles.path}
        title={title}
        data-from-start={name.endsWith("/") || undefined}
        data-deleted={deleted || undefined}
      >
        <bdi>
          {marked ? (
            <Marked text={shown} {...marked} />
          ) : (
            <>
              {whole ? directory : <span className={styles.directory}>{directory}</span>}
              {name}
            </>
          )}
        </bdi>
      </span>
    </span>
  );
}

/** A directory's path, or the end of it that is `shown`, after the `Folder` icon. */
export function DirectoryPath({ shown, path }: { shown: string; path: string }) {
  return (
    <Path
      shown={shown}
      title={path}
      icon={
        <span className={styles.icon}>
          <TextIcon icon={Folder} />
        </span>
      }
    />
  );
}
