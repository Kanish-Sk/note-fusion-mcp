pipeline {
    agent any

    environment {
        IMAGE_NAME = 'note-fusion-mcp'
        COMPOSE_PROJECT = 'note-fusion-mcp'
    }

    stages {
        stage('Build Image') {
            steps {
                // Built natively on this server (ARM64), tagged with the build number and latest.
                sh '''
                    docker build -t "$IMAGE_NAME:$BUILD_NUMBER" -t "$IMAGE_NAME:latest" .
                '''
            }
        }

        stage('Deploy') {
            when { branch 'main' }
            steps {
                sh '''
                    docker compose -p "$COMPOSE_PROJECT" -f docker-compose.yml up -d --no-build --pull never

                    echo "Waiting for the MCP server to become healthy..."
                    for i in $(seq 1 30); do
                        if docker exec note-fusion-mcp python -c "import urllib.request; urllib.request.urlopen('http://localhost:8001/health', timeout=3)" 2>/dev/null; then
                            echo "MCP server is up (build $BUILD_NUMBER)."
                            exit 0
                        fi
                        sleep 2
                    done
                    echo "MCP server did not become healthy in time; last logs:"
                    docker logs --tail 80 note-fusion-mcp
                    exit 1
                '''
            }
        }

        // Keep the last 3 numbered images for rollback.
        stage('Prune Old Images') {
            steps {
                sh '''
                    docker images "$IMAGE_NAME" --format '{{.Tag}}' | grep -E '^[0-9]+$' | sort -rn | tail -n +4 \
                        | xargs -r -I{} docker rmi "$IMAGE_NAME:{}" || true
                '''
            }
        }
    }

    post {
        always { cleanWs() }
        success { echo "Build succeeded!" }
        failure { echo "Build failed!" }
    }
}
