# Base image
FROM python:3.13-slim

# Set work directory
WORKDIR /home/docker/github-backup

# git runs the backups, tini reaps orphaned processes as PID 1
RUN apt-get update && \
    apt-get install -y git tini && \
    rm -rf /var/lib/apt/lists/*

# Copy the necessary files
COPY github_backup/ ./github_backup/
COPY pyproject.toml README.md backup.sh config.json.example ./

# Install project dependencies
RUN pip install --no-cache-dir -e .

# Set permissions
RUN chmod -R 775 /home/docker && \
    chown -R 99:100 /home/docker

# Use the non-root user to run the container
USER 99:100

# Run the script
ENTRYPOINT ["tini", "--"]
CMD ["./backup.sh"]
